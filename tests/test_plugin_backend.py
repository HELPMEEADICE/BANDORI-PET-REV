"""Exercise the shipped extension with isolated state and real Qt workers."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from bandori_core import _pet_plugin as backend
from plugin_system import PluginError, PluginInstaller, PluginStateStore, plugin_paths
from plugin_system.bridge import PluginComponentBridge
from plugin_system.protocol import RpcRemoteError
from plugin_system.registry import permission_allowed
from plugin_system.scanner import scan_plugins
from plugin_system.supervisor import PluginSupervisor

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


def test_real_host_with_versioned_permissions(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "launch-" + uuid4().hex)
    monkeypatch.setenv("BANDORI_PLUGIN_RPC_NAME", "")
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "")
    host = PluginSupervisor(paths=plugin_paths(tmp_path / "home"))
    settings = PluginComponentBridge("settings")
    try:
        assert settings.connect()
        ready = QSignalSpy(host.plugin_started)
        ticks = []
        for i in (1, 2):
            folder = package(tmp_path / str(i), f"{i}.0")
            QTimer.singleShot(0, lambda: ticks.append(True))
            preview = settings.plugin_admin("stage_local", {"path": str(folder)})
            assert ticks
            settings.plugin_admin("commit", {"token": preview["token"], "enable": True})
            assert ready.count() >= i or ready.wait(8000)
            assert host._lifecycle.is_ready(ID)
            assert host.dispatch_event("test.before", {})["payload"]["observed"]
            assert host.services.resolve("test.echo").handler({"echo": i}) == {"echo": i}
            host._require_event_permission(ID, "intercept", "test.before")
            with pytest.raises(RpcRemoteError, match="granted"):
                host._require_event_permission(ID, "intercept", "private.before")
        host.reload_plugin(ID)
        assert ready.count() >= 3 or ready.wait(8000)
        assert host._read_storage(ID)["runs"] == 3
        host.stop_plugin(ID)
        host.installer.set_permissions(ID, {})
        with pytest.raises(RpcRemoteError, match="granted"):
            host._require_event_permission(ID, "intercept", "test.before")
        assert not host.events.subscriptions("test.before")
        assert host.services.resolve("test.echo") is None
        host.installer.uninstall(ID)
        assert host._read_storage(ID)["runs"] == 3
        assert not host.installer.list_installed()
        assert not any(host.paths.staging.iterdir())
    finally:
        settings.close()
        host.close()
        app.processEvents()
    assert not host._processes and not host._plugin_peers


def test_stop_cannot_revoke_replacement_started_by_stopped_slot(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "restart-" + uuid4().hex)
    monkeypatch.setenv("BANDORI_PLUGIN_RPC_NAME", "")
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "")
    host = PluginSupervisor(paths=plugin_paths(tmp_path / "home"))
    try:
        preview = host.installer.stage_local(package(tmp_path / "source"))
        host.installer.commit(preview.token, enable=True)
        ready = QSignalSpy(host.plugin_started)
        host.start_plugin(ID)
        assert ready.count() or ready.wait(8000)
        host.plugin_stopped.connect(host.start_plugin)
        host.stop_plugin(ID)
        assert ready.count() >= 2 or ready.wait(8000)
        assert host._lifecycle.is_ready(ID)
        assert host.services.resolve("test.echo").handler({"data": 1}) == {"data": 1}
        assert host._read_storage(ID)["runs"] == 2
    finally:
        host.close()
        app.processEvents()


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
