"""Main-process services, permission boundaries and failures in real plugin workers."""
import json
import os

import pytest
from PySide6.QtWidgets import QApplication

from plugin_system.paths import plugin_paths
from plugin_system.protocol import RpcRemoteError
from plugin_system.redaction import SECRET_MARKER_KEY
from plugin_system.sdk import PluginContext
from tests.native_plugin_host import NativeHost, wait_until

ID = "org.test.main"
SERVICES = {
    "config.get": "config.read", "config.set": "config.write",
    "windows.open_chat": "chat.window", "windows.open_settings": "ui.settings",
    "pet.reload": "pet.control", "models.list": "models.read", "ipc.broadcast": "ipc.raw",
    "reminders.reload": "reminders.write", "app.quit": "app.quit",
}


@pytest.fixture(scope="module", autouse=True)
def application():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def package(path, source, *, permissions=None, native=False):
    path.mkdir()
    (path / "plugin.json").write_text(json.dumps({
        "schema_version": 1, "id": ID, "name": "Host services", "version": "1.0",
        "api": ">=1", "app": ">=1", "language": "python",
        "execution": "native" if native else "managed",
        "entrypoints": {"main" if native else "worker": "main.py"},
        "permissions": permissions or {},
    }), encoding="utf-8")
    (path / "main.py").write_text(source, encoding="utf-8")
    return path


def test_runtime_operations_keep_limits_and_safe_mode(tmp_path):
    source = package(tmp_path / "plugin", f"""
def activate(ctx):
    ctx.storage.set("info", ctx.services.call("app.info"))
    for name in {list(SERVICES)!r}:
        try:
            ctx.services.call(name, {{}})
        except Exception as exc:
            ctx.storage.set(name, exc.code)
""")
    paths = plugin_paths(tmp_path / "home")
    with NativeHost(paths) as host:
        host.wait_ready(host.install(source))
        values = host.read_storage(ID)
        info = values.pop("info")
        assert info["name"] == "BandoriPet" and not info["safe_mode"]
        assert values == {name: "permission_denied" for name in SERVICES}
        with host.settings_transport() as transport:
            services = PluginContext("org.test.settings", transport).services
            assert services.call("reminders.reload") is False
            services.call("ipc.broadcast", {"line": "x" * 70000})
            services.call("ipc.broadcast", {"line": "愛" * 70000})
            with pytest.raises(RpcRemoteError):
                services.call("ipc.broadcast", {"line": "a\nb"})
            assert host.history("ipc.broadcast") == [{"line": "x" * 65535}, {"line": "愛" * 21845}]
    with NativeHost(paths, safe_mode=True) as host:
        assert not host.admin("status")
        with host.settings_transport() as transport, pytest.raises(RpcRemoteError) as denied:
            transport.call("services.call", {"service": "app.info"})
        assert denied.value.code == "unauthorized"


def hook(path):
    return package(path, """
def activate(ctx):
    def change(data):
        ctx.storage.set("before", data)
        if data["key"] == "cancel":
            return {"action": "cancel", "reason": "blocked"}
        if data["key"] == "theme":
            return {"patch": {"key": "api_key", "value": "dark"}}
        return {"patch": {"key": "theme", "value": "other"}}
    ctx.events.on("config.write.before", change)
    ctx.events.on("config.written", lambda data: ctx.storage.set("written", data))
""", permissions={"events": {"observe": ["config.written"], "intercept": ["config.write.before"]}})


def test_secret_key_and_value_never_follow_event_patches(tmp_path):
    with NativeHost(plugin_paths(tmp_path / "home")) as host:
        host.wait_ready(host.install(hook(tmp_path / "plugin")))
        with host.settings_transport() as transport:
            services = PluginContext("org.test.settings", transport).services
            assert services.call("config.set", {"key": "api_key", "value": "original"}) == {"ok": True}
            wait_until(lambda: host.read_storage(ID).get("written"))
            assert host.read_storage(ID) == {
                "before": {"key": "api_key", "value": {SECRET_MARKER_KEY: True}},
                "written": {"key": "api_key", "saved": True},
            }
            assert host.history("config.set") == [{"key": "api_key", "value": "original"}]


def test_secret_redirect_and_cancelled_or_invalid_writes(tmp_path):
    with NativeHost(plugin_paths(tmp_path / "home"), config={"_save_failed": True}) as host:
        host.wait_ready(host.install(hook(tmp_path / "plugin")))
        with host.settings_transport() as transport:
            services = PluginContext("org.test.settings", transport).services
            with pytest.raises(RpcRemoteError) as bad:
                services.call("config.set", None)
            assert bad.value.code == "invalid_params"
            assert services.call("config.set", {"key": "cancel"}) == {
                "ok": False, "cancelled": True, "reason": "blocked",
            }
            assert not host.history("config.set")
            assert "written" not in host.read_storage(ID)
            assert services.call("config.set", {"key": "theme"}) == {"ok": False}
            wait_until(lambda: host.read_storage(ID).get("written"))
            assert host.history("config.set") == [{"key": "theme", "value": "dark"}]
            assert host.read_storage(ID)["written"] == {"key": "theme", "saved": False}


@pytest.mark.parametrize("source", ["event", "journal"])
def test_shutdown_releases_both_runtimes_on_error(tmp_path, source):
    paths = plugin_paths(tmp_path / "home")
    plugin = package(tmp_path / "plugin", f"""
def activate_native(host):
    def shutdown(_payload):
        if {source!r} == "event":
            raise RuntimeError("test event failure")
    host.api.events.on("app.shutdown", shutdown)
def deactivate_native(_reason):
    if {source!r} == "journal":
        raise RuntimeError("test native shutdown failure")
""", native=True)
    with NativeHost(paths) as installer:
        installer.install(plugin)
    with NativeHost(paths) as host:
        host.wait_ready("native:main")
        assert host.state.load()["native_startup_journal"]
        if source == "journal":
            # Simulate an unavailable journal without touching a user state file.
            old = paths.state_file.with_name("test-journal-backup.json")
            paths.state_file.replace(old)
            paths.state_file.mkdir()
        children = host.children()
    assert not any(child.is_running() for child in children)
    if source == "event":
        assert not host.state.load()["native_startup_journal"]
    else:
        assert paths.state_file.is_dir() and old.is_file()
