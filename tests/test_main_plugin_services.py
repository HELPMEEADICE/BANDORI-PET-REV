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


def test_native_main_controller_models_tray_ipc_and_atomic_config(tmp_path):
    paths = plugin_paths(tmp_path / "home")
    plugin = package(tmp_path / "main", """
def activate_native(host):
    settings = host.objects["config"]
    language = settings.get("language")
    assert settings.get("theme", "automatic") == "automatic"
    settings.update({"language": "zh", "theme": "dark"})
    assert settings.save()
    models = host.objects["model_manager"]
    models.rescan()
    details = {
        "operation": host.controller.call("configured_models")[0]["character"],
        "operations": list(host.controller.operations()),
        "path": models.get_model_json_path("fixture", "default"),
        "peer": host.objects["ipc"]["peers"]["fixture"]["character"],
        "language": language,
    }
    tray = host.objects["tray"]
    action = tray["menu"].addAction("Extension action")
    action.triggered.connect(lambda: host.api.storage.set("triggered", True))
    assert tray.showMessage("Extension", "Message")
    host.api.storage.set("details", details)
""", native=True)
    with NativeHost(paths) as installer:
        installer.install(plugin)
    with NativeHost(paths, config={"language": "en"}) as host:
        host.wait_ready("native:main")
        details = host.read_storage(ID)["details"]
        assert details == {
            "operation": "fixture", "path": "example.model3.json", "peer": "愛音", "language": "en",
            "operations": ["broadcast_ipc", "configured_models", "open_chat", "open_settings", "quit", "reload_pets"],
        }
        assert host.history("native.config.patch") == [{
            "changes": {"language": "zh", "theme": "dark"}, "expected": {"language": "en", "theme": None},
        }]
        assert host.history("native.tray.notify") == [{"title": "Extension", "text": "Message"}]
        entry, = wait_until(lambda: host.request("component.contributions.list", {"kind": "ui", "location": "tray"}))
        assert entry["spec"]["label"] == "Extension action"
        host.notify_event("tray.action", {"plugin_id": ID, "component_id": entry["id"]})
        wait_until(lambda: host.read_storage(ID).get("triggered"))
    assert not host.state.load()["native_startup_journal"]


def test_native_main_application_quit_has_a_host_receipt(tmp_path):
    paths = plugin_paths(tmp_path / "home")
    plugin = package(tmp_path / "main", """
from PySide6.QtCore import QTimer

def activate_native(host):
    QTimer.singleShot(250, host.application.quit)
""", native=True)
    with NativeHost(paths) as installer:
        installer.install(plugin)
    with NativeHost(paths) as host:
        wait_until(lambda: host.history("app.quit"))
        wait_until(lambda: not host.admin("status"))
        assert host.history("app.quit") == [{}]
    assert not host.state.load()["native_startup_journal"]


def test_native_components_share_state_but_have_separate_operation_grants(tmp_path):
    paths = plugin_paths(tmp_path / "home")
    plugin = package(tmp_path / "native", """
from plugin_system.protocol import RpcRemoteError

def activate_native(host):
    if host.component in ("pet", "chat"):
        try:
            host.controller.request("app.quit")
        except RpcRemoteError as denied:
            host.api.storage.set(host.component + "_denied", denied.code)
        if host.component == "pet":
            host.window.hide()
            host.window.show()
        else:
            host.controller.call("open_chat", False)
        host.api.storage.set(host.component, list(host.controller.operations()))
    else:
        if host.component == "radial":
            host.controller({"character_id": "fixture"})
            host.objects["close_menu"]("fixture")
        host.api.storage.set(host.component, True)
""", native=True)
    manifest = json.loads((plugin / "plugin.json").read_bytes())
    components = ("main", "pet", "chat", "radial")
    manifest["entrypoints"] = dict.fromkeys(components, "main.py")
    (plugin / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    with NativeHost(paths) as installer:
        installer.install(plugin)
    with NativeHost(paths) as host:
        for component in components:
            host.wait_ready("native:" + component)
        assert host.read_storage(ID) == {
            "main": True, "radial": True,
            "pet": ["pet.info", "pet.visibility.set"],
            "chat": ["chat.info", "chat.interrupt", "chat.message.local", "chat.send", "open_chat"],
            "chat_denied": "unauthorized", "pet_denied": "unauthorized",
        }
        assert host.history("app.quit") == []
        assert host.history("pet.visibility.set") == [{"visible": False}, {"visible": True, "force": False}]
        assert host.history("windows.open_chat") == [{"show": False}]
        assert host.history("radial.show_payload") == [{"character_id": "fixture"}]
        assert host.history("radial.close_menu") == [{"character_id": "fixture"}]
        assert len(host.state.load()["native_startup_journal"]) == len(components)
    assert not host.state.load()["native_startup_journal"]
