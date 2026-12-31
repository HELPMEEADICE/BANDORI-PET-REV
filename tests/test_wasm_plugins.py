"""Exercise the Rust guest through the real installer and local worker protocol."""

import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest
import psutil
from PySide6.QtWidgets import QApplication

from plugin_system.bridge import PluginComponentBridge
from plugin_system.installer import PluginInstaller
from plugin_system.models import PluginError, PluginManifest
from plugin_system.paths import plugin_paths
from tests.native_plugin_host import NativeHost, binary
from plugin_system.wasm_worker import worker_path


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/plugins/wasm_managed"
MANIFEST = EXAMPLE / "plugin.json"
EMPTY_MODULE = b"\x00asm\x01\x00\x00\x00"


def test_wasm_requires_managed_worker():
    raw = json.loads(MANIFEST.read_bytes())
    manifest = PluginManifest.from_dict(raw)
    assert manifest.language == "wasm"
    assert manifest.execution == "managed"
    assert manifest.entrypoints == {"worker": "main.wasm"}
    with pytest.raises(PluginError):
        PluginManifest.from_dict({**raw, "execution": "native", "entrypoints": {"pet": "main.wasm"}})
    with pytest.raises(PluginError):
        PluginManifest.from_dict({**raw, "entrypoints": {"worker": "main.wasm", "pet": "pet.wasm"}})


@pytest.mark.parametrize(("name", "payload", "rule"), [
    ("main.lua", b"return {}", "ENTRYPOINT_LANGUAGE_MISMATCH"),
    ("main.wasm", b"invalid", "INVALID_WASM"),
    ("main.wasm", EMPTY_MODULE, "INVALID_WASM"),
])
def test_unsafe_wasm_package_cannot_be_installed(tmp_path, name, payload, rule):
    source = tmp_path / "source"
    source.mkdir()
    raw = json.loads(MANIFEST.read_bytes())
    raw["entrypoints"]["worker"] = name
    (source / "plugin.json").write_text(json.dumps(raw), encoding="utf-8")
    (source / name).write_bytes(payload)
    installer = PluginInstaller(plugin_paths(tmp_path / "home"))
    preview = installer.stage_local(source)
    assert any(f.rule == rule and f.blocking for f in preview.report.findings)
    with pytest.raises(PluginError, match="blocking"):
        installer.commit(preview, enable=True)


@pytest.fixture(scope="module")
def application():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def supervisor(application, tmp_path):
    with NativeHost(plugin_paths(tmp_path / "插件 home")) as host:
        yield host

@pytest.fixture
def example(supervisor, tmp_path):
    assert worker_path().is_file()

    target = Path(os.environ.get("CARGO_TARGET_DIR") or EXAMPLE / "target")
    guest = target / "wasm32-unknown-unknown/release/wasm_managed.wasm"
    assert guest.is_file(), f"Build the Rust example first: {guest}"
    package = tmp_path / "example.bdplugin"
    with zipfile.ZipFile(package, "w") as archive:
        archive.write(MANIFEST, "plugin.json")
        archive.write(guest, "main.wasm")
    return supervisor.install(package, enable=False)

@pytest.fixture
def chat(supervisor):
    bridge = PluginComponentBridge("chat")
    try:
        assert bridge.connect()
        yield bridge
    finally:
        bridge.close()


def test_rust_worker_callbacks_storage_and_shutdown(supervisor, example, chat):
    supervisor.set_enabled(example, True)
    pid = supervisor.wait_ready(example)
    # The offline validator prefers installed/release builds. The supervisor
    # must run exactly the worker from the profile selected by the test host.
    assert Path(psutil.Process(pid).exe()).resolve() == binary("bandori-wasm-worker").resolve()
    assert not any("python" in child.name().lower() for child in supervisor.children())

    result = chat.dispatch_event("chat.message.before", {"text": "你好"})
    assert result["errors"] == []
    assert result["payload"]["text"] == "你好 [WASM plugin]"
    command, = chat.contributions("commands")
    assert "/wasmhello" in command["spec"]["triggers"]

    def invoke():
        return chat.invoke_contribution("commands", command["id"], {"text": "/wasmhello"})

    assert invoke() == {"text": "Hello from WASM #1"}
    assert invoke() == {"text": "Hello from WASM #2"}
    assert supervisor.read_storage(example)["count"] == 2
    storage = supervisor.storage_path(example)
    storage.write_bytes(b"{")
    assert invoke() == {"text": "WASM counter unavailable"}
    assert storage.read_bytes() == b"{"

    supervisor.set_enabled(example, False)
    assert example not in supervisor.admin("status")
    assert not chat.has_event_subscribers("chat.message.before")
    assert not chat.contributions("commands")
    log = (supervisor.paths.logs / f"{example}.log").read_text(encoding="utf-8")
    assert "WASM managed example activated" in log
    assert "storage_corrupt" in log
    assert "WASM managed example stopped: disabled" in log
    assert not supervisor.history("plugin.fault")


def test_wasm_upgrade_and_rollback_restart_with_private_storage(supervisor, example, chat, tmp_path):
    original = supervisor.admin("list")[0]["active"]
    package = tmp_path / "upgrade"
    package.mkdir()
    manifest = json.loads(MANIFEST.read_bytes())
    manifest.update(version="1.1.0", entrypoints={"worker": "updated.wasm"})
    (package / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    shutil.copyfile(Path(original["path"]) / "main.wasm", package / "updated.wasm")

    settings = PluginComponentBridge("settings")
    try:
        preview = settings.plugin_admin("stage_local", {"path": str(package)})
        for count, (operation, params, entry) in enumerate([
            ("set_enabled", {"plugin_id": example, "enabled": True}, "main.wasm"),
            ("commit", {"token": preview["token"], "enable": True}, "updated.wasm"),
            ("rollback", {"plugin_id": example}, "main.wasm"),
        ], start=1):
            settings.plugin_admin(operation, params)
            pid = supervisor.wait_ready(example)
            assert entry in psutil.Process(pid).cmdline()
            command, = chat.contributions("commands")
            result = chat.invoke_contribution("commands", command["id"], {"text": "/wasmhello"})
            assert result == {"text": f"Hello from WASM #{count}"}
        assert not supervisor.history("plugin.fault")
    finally:
        settings.close()


def test_recursive_service_callback_is_rejected_without_stopping_worker(supervisor, example, chat, tmp_path):
    supervisor.set_enabled(example, True)
    supervisor.wait_ready(example)
    # A second managed guest calls into the component while it is handling
    # an event. Dispatch must isolate only that busy peer, keeping WASM live.
    package = tmp_path / "recursive"
    package.mkdir()
    manifest = json.loads(MANIFEST.read_bytes())
    manifest.update(id="org.test.recursive", language="python", entrypoints={"worker": "main.py"},
                    permissions={"events": {"intercept": ["test.before", "chat.message.before"]}})
    (package / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (package / "main.py").write_text("""
def activate(ctx):
    def trigger(data):
        return {"patch": {"nested": ctx.services.call("dispatch", data)}}
    ctx.events.on("test.before", trigger)
    ctx.events.on("chat.message.before", lambda _: None)
""", encoding="utf-8")
    chat.register_service("dispatch", lambda payload: chat.dispatch_event("chat.message.before", payload))
    plugin_id = supervisor.install(package)
    supervisor.wait_ready(plugin_id)
    result = chat.dispatch_event("test.before", {"text": "nested"})["payload"]["nested"]
    assert result["errors"] == [{"plugin_id": plugin_id, "error": "plugin_busy"}]
    assert result["payload"]["text"] == "nested [WASM plugin]"
    assert chat.dispatch_event("chat.message.before", {"text": "OK"})["payload"]["text"] == "OK [WASM plugin]"
    assert not supervisor.history("plugin.fault")

@pytest.mark.parametrize("failure", ["permission_denied", "invalid_module"])
def test_failed_wasm_activation_never_becomes_ready(supervisor, example, failure, chat):
    if failure == "permission_denied":
        supervisor.admin("set_permissions", plugin_id=example,
                         permissions={"events": {"intercept": ["chat.message.before"]}})
    else:
        active = supervisor.admin("list")[0]["active"]
        (Path(active["path"]) / "main.wasm").write_bytes(EMPTY_MODULE)
    supervisor.set_enabled(example, True)
    supervisor.wait_fault(example)
    assert not chat.has_event_subscribers("chat.message.before")
    assert not chat.contributions("commands")
    assert not supervisor.request("chat.snapshot")["hooks"]

    if failure == "permission_denied":
        log = (supervisor.paths.logs / f"{example}.log").read_text(encoding="utf-8")
        assert "permission_denied" in log
