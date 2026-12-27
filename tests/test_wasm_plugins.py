"""Exercise the Rust guest through the real installer and local worker protocol."""

import json
import os
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from plugin_system.bridge import PluginComponentBridge
from plugin_system.installer import PluginInstaller
from plugin_system.models import PluginError, PluginManifest
from plugin_system.paths import plugin_paths
from plugin_system.supervisor import PluginSupervisor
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
def supervisor(application, tmp_path, monkeypatch):
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "wasm-" + uuid.uuid4().hex)
    monkeypatch.setenv("BANDORI_PLUGIN_RPC_NAME", "")
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "")
    host = PluginSupervisor(paths=plugin_paths(tmp_path / "插件 home"))
    try:
        yield host
    finally:
        host.close()


@pytest.fixture
def example(supervisor, tmp_path):
    try:
        worker_path()
    except PluginError as exc:
        pytest.skip(str(exc))
    target = Path(os.environ.get("CARGO_TARGET_DIR") or EXAMPLE / "target")
    guest = target / "wasm32-unknown-unknown/release/wasm_managed.wasm"
    if not guest.is_file():
        pytest.skip(f"Build the Rust example first: {guest}")
    package = tmp_path / "example.bdplugin"
    with zipfile.ZipFile(package, "w") as archive:
        archive.write(MANIFEST, "plugin.json")
        archive.write(guest, "main.wasm")
    preview = supervisor.installer.stage_local(package)
    assert not preview.report.blocked, preview.report.findings
    supervisor.installer.commit(preview, enable=False)
    return preview.manifest.id


@pytest.fixture
def chat(supervisor):
    bridge = PluginComponentBridge("chat")
    try:
        assert bridge.connect()
        yield bridge
    finally:
        bridge.close()


def test_rust_worker_callbacks_storage_and_shutdown(supervisor, example, chat):
    ready = QSignalSpy(supervisor.plugin_started)
    faults = QSignalSpy(supervisor.plugin_faulted)
    supervisor.set_enabled(example, True)
    assert ready.count() or ready.wait(8000)
    assert Path(supervisor._processes[example].program()) == worker_path()

    result = chat.dispatch_event("chat.message.before", {"text": "你好"})
    assert result["errors"] == []
    assert result["payload"]["text"] == "你好 [WASM plugin]"
    command, = chat.contributions("commands")
    assert "/wasmhello" in command["spec"]["triggers"]

    def invoke():
        return chat.invoke_contribution("commands", command["id"], {"text": "/wasmhello"})

    assert invoke() == {"text": "Hello from WASM #1"}
    assert invoke() == {"text": "Hello from WASM #2"}
    assert supervisor._read_storage(example)["count"] == 2
    storage = supervisor._storage_path(example)
    storage.write_bytes(b"{")
    assert invoke() == {"text": "WASM counter unavailable"}
    assert storage.read_bytes() == b"{"

    supervisor.set_enabled(example, False)
    assert example not in supervisor._processes
    assert not chat.has_event_subscribers("chat.message.before")
    assert not chat.contributions("commands")
    log = (supervisor.paths.logs / f"{example}.log").read_text(encoding="utf-8")
    assert "WASM managed example activated" in log
    assert "storage_corrupt" in log
    assert "WASM managed example stopped: disabled" in log
    assert faults.count() == 0


def test_wasm_upgrade_and_rollback_restart_with_private_storage(supervisor, example, chat, tmp_path):
    original = supervisor.installer.list_installed()[0]["active"]
    package = tmp_path / "upgrade"
    package.mkdir()
    manifest = json.loads(MANIFEST.read_bytes())
    manifest.update(version="1.1.0", entrypoints={"worker": "updated.wasm"})
    (package / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    shutil.copyfile(Path(original["path"]) / "main.wasm", package / "updated.wasm")

    settings = PluginComponentBridge("settings")
    faults = QSignalSpy(supervisor.plugin_faulted)
    try:
        preview = settings.plugin_admin("stage_local", {"path": str(package)})
        for count, (operation, params, entry) in enumerate([
            ("set_enabled", {"plugin_id": example, "enabled": True}, "main.wasm"),
            ("commit", {"token": preview["token"], "enable": True}, "updated.wasm"),
            ("rollback", {"plugin_id": example}, "main.wasm"),
        ], start=1):
            ready = QSignalSpy(supervisor.plugin_started)
            settings.plugin_admin(operation, params)
            assert ready.count() or ready.wait(8000), operation
            assert entry in supervisor._processes[example].arguments()
            command, = chat.contributions("commands")
            result = chat.invoke_contribution("commands", command["id"], {"text": "/wasmhello"})
            assert result == {"text": f"Hello from WASM #{count}"}
        assert faults.count() == 0
    finally:
        settings.close()


def test_recursive_service_callback_is_rejected_without_stopping_worker(supervisor, example, chat):
    ready = QSignalSpy(supervisor.plugin_started)
    supervisor.set_enabled(example, True)
    assert ready.count() or ready.wait(8000)
    supervisor.register_service(
        "dispatch", lambda payload: supervisor.dispatch_event("chat.message.before", payload)
    )
    result = supervisor._peer_plugin_call(
        supervisor._plugin_peers[example], "services.call", {"service": "dispatch", "payload": {}}
    )
    assert result["errors"] == [{"plugin_id": example, "error": "Plugin is waiting for a host call"}]
    assert chat.dispatch_event("chat.message.before", {"text": "OK"})["payload"]["text"] == "OK [WASM plugin]"


@pytest.mark.parametrize("failure", ["permission_denied", "invalid_module"])
def test_failed_wasm_activation_never_becomes_ready(supervisor, example, failure):
    if failure == "permission_denied":
        supervisor.installer.set_permissions(example, {"events": {"intercept": ["chat.message.before"]}})
    else:
        active = supervisor.installer.list_installed()[0]["active"]
        (Path(active["path"]) / "main.wasm").write_bytes(EMPTY_MODULE)
    ready = QSignalSpy(supervisor.plugin_started)
    faults = QSignalSpy(supervisor.plugin_faulted)
    stopped = QSignalSpy(supervisor.plugin_stopped)
    supervisor.set_enabled(example, True)
    assert stopped.count() or stopped.wait(8000)
    assert faults.count() > 0
    assert ready.count() == 0
    assert not supervisor.events.subscriptions("chat.message.before")
    assert not supervisor.contributions.list("commands")
    if failure == "permission_denied":
        log = (supervisor.paths.logs / f"{example}.log").read_text(encoding="utf-8")
        assert "permission_denied" in log
