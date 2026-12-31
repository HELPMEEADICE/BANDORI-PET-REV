"""Exercise the shipped extension with isolated state and real Qt workers."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from bandori_core import _pet_plugin as backend
from plugin_system import PluginError, PluginInstaller, PluginStateStore, plugin_paths
from plugin_system.bridge import PluginComponentBridge
from plugin_system.protocol import RpcRemoteError
from plugin_system.registry import permission_allowed
from plugin_system.scanner import scan_plugins
from tests.native_plugin_host import NativeHost, wait_until

ID = "org.test.lifecycle"


def package(root: Path, version: str = "1.0") -> Path:
    root.mkdir()
    (root / "plugin.json").write_text(json.dumps({
        "schema_version": 1, "id": ID, "name": "Integration test", "version": version,
        "api": ">=1", "app": ">=1", "language": "python", "entrypoints": {"worker": "main.py"},
        "permissions": {"events": {"intercept": ["test.*"]}, "services": {"register": True}},
    }), encoding="utf-8")
    (root / "main.py").write_text("""
def activate(ctx):
    ctx.storage.set("runs", ctx.storage.get("runs", 0) + 1)
    ctx.services.register("test.echo", lambda data: data)
    ctx.events.on("test.before", lambda data: {"patch": {"observed": True}})
""", encoding="utf-8")
    return root


def test_native_grants_and_mutations():
    assert backend.BACKEND == "rust-pet-plugin"
    assert permission_allowed is backend.permission_allowed
    grants = {"path": {"leaf": ["a.b"]}}
    assert permission_allowed(grants, "path.leaf.a.b")
    grants["path"]["leaf"].clear()
    assert not permission_allowed(grants, "path.leaf.a.b")
    assert not permission_allowed({"foo": 1}, "foo")
    assert not permission_allowed({"*": False}, "path.leaf")
    assert not backend.origin_matches("https://*.example.org", "https://example.org/")
    assert backend.origin_matches("https://*.example.org", "https://a.example.org:443/")
    assert not backend.origin_matches("https://*.example.org", "https://a.example.org:8080/")


def test_untrusted_preview_and_duplicate_discovery(tmp_path):
    packages = tmp_path / "scan"
    packages.mkdir()
    first = package(packages / "a")
    package(packages / "b")
    results = scan_plugins(packages)
    assert results[0]["manifest"]["id"] == ID
    assert "Duplicate" in results[1]["error"]
    installer = PluginInstaller(plugin_paths(tmp_path / "home"))
    preview = installer.stage_local(first)
    (Path(preview.staging_path) / "payload/main.py").write_text("import subprocess")
    with pytest.raises(PluginError, match="changed"):
        installer.commit(preview)
    installer.cancel(preview)
    assert not installer.list_installed()
    assert not list(installer.paths.staging.iterdir())
    (first / "main.py").write_text("import subprocess")
    blocked = installer.stage_local(first)
    assert blocked.report.blocked
    blocked.report.findings.clear()
    with pytest.raises(PluginError, match="blocking"):
        installer.commit(blocked)
    installer.cancel(blocked)


def test_atomic_storage_and_stale_writer(tmp_path):
    paths = plugin_paths(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: backend.storage_call(paths.data, ID, "storage.set", str(i), i), range(20)))
    assert backend.read_storage(paths.data, ID) == {str(i): i for i in range(20)}
    assert backend.read_storage(paths.data, "org.test.other") == {}
    before, state = backend.snapshot(paths.state_file)
    store = PluginStateStore(paths)
    store.set_plugin(ID, {"enabled": True})
    with pytest.raises(PluginError, match="changed"):
        backend.save_state(paths.state_file, state, before)
    assert store.plugin(ID)["enabled"]


def test_real_host_with_versioned_permissions(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    with NativeHost(plugin_paths(tmp_path / "home")) as host:
        settings = PluginComponentBridge("settings")
        try:
            assert settings.connect()
            ticks = []
            for i in (1, 2):
                folder = package(tmp_path / str(i), f"{i}.0")
                QTimer.singleShot(0, lambda: ticks.append(True))
                preview = settings.plugin_admin("stage_local", {"path": str(folder)})
                assert len(ticks) == i
                settings.plugin_admin("commit", {"token": preview["token"], "enable": True})
                pid = host.wait_ready(ID)
                assert host.dispatch_event("test.before", {})["payload"]["observed"]
                with host.settings_transport() as transport:
                    assert transport.call("services.call", {
                        "service": "test.echo", "payload": {"echo": i}
                    }) == {"echo": i}
                assert not settings.has_event_subscribers("private.before")
                with pytest.raises(RpcRemoteError) as denied:
                    settings.plugin_admin("set_permissions", {
                        "plugin_id": ID, "permissions": {"events": {"intercept": ["private.before"]}},
                    })
                assert denied.value.code == "unauthorized"
                assert host.wait_ready(ID) == pid
            settings.plugin_admin("reload", {"plugin_id": ID})
            assert host.wait_ready(ID) != pid
            assert host.read_storage(ID)["runs"] == 3
            host.set_enabled(ID, False)
            settings.plugin_admin("set_permissions", {"plugin_id": ID, "permissions": {}})
            assert not settings.has_event_subscribers("test.before")
            with host.settings_transport() as transport, pytest.raises(RpcRemoteError) as missing:
                transport.call("services.call", {"service": "test.echo", "payload": {}})
            assert missing.value.code == "service_not_found"
            settings.plugin_admin("uninstall", {"plugin_id": ID})
            assert host.read_storage(ID)["runs"] == 3
            assert not settings.plugin_admin("list")
            assert not any(host.paths.staging.iterdir())
        finally:
            settings.close()
            app.processEvents()
        assert not host.admin("status")
        wait_until(lambda: not host.admin("diagnostics")["peers"])


def test_stop_cannot_revoke_replacement_started_by_stopped_slot(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    with NativeHost(plugin_paths(tmp_path / "home")) as host:
        host.install(package(tmp_path / "source"))
        old = host.wait_ready(ID)
        # The old connection's EOF can race with the replacement's auth.
        host.admin("reload", plugin_id=ID)
        assert host.wait_ready(ID) != old
        app.processEvents()
        with host.settings_transport() as transport:
            assert transport.call("services.call", {
                "service": "test.echo", "payload": {"data": 1}
            }) == {"data": 1}
        assert host.read_storage(ID)["runs"] == 2
        assert host.admin("diagnostics")["peers"] <= 2

@pytest.mark.skipif(os.name != "nt", reason="Windows open file without FILE_SHARE_DELETE")
def test_locked_storage_replacement_preserves_file(tmp_path):
    paths = plugin_paths(tmp_path)
    backend.storage_call(paths.data, ID, "storage.set", "flag", False)
    path = paths.data / ID / "storage.json"
    old = path.read_bytes()
    with path.open("rb"), pytest.raises(backend.HostError) as failure:
        backend.storage_call(paths.data, ID, "storage.set", "flag", True)
    assert failure.value.args[0] == "storage_write_error"
    assert path.read_bytes() == old
    assert list(path.parent.iterdir()) == [path]


def test_canonical_signed_inventory_matches_original_publisher():
    import hashlib
    from plugin_system.signing import build_signed_files_document

    files = {"中文.py": b"print(1)", "main.py": b"\n", "META-INF/files.json": b"old"}
    expected = json.dumps({
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items() if not k.startswith("META-INF/")},
        "algorithm": "sha256", "publisher": "発行者",
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert build_signed_files_document(files, publisher=" 発行者 ") == expected
