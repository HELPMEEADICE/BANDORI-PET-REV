"""Offline checks for the Rust chat launcher and its private RPC pipe."""
import base64
from concurrent.futures import Future
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QApplication

from bandori_companion.companion_controller import CompanionProtocolError
from bandori_core import native_chat
from bandori_core.native_chat_gateway import Gateway
from bandori_core.owned_processes import OwnedProcesses
from bandori_core.relationship_memory import user_key_from_config


@pytest.fixture(scope="module", autouse=True)
def application():
    app = QCoreApplication.instance() or QApplication([])
    yield app


@pytest.mark.parametrize(("platform", "name"), [("win32", "bandori-chat.exe"), ("linux", "bandori-chat")])
def test_source_discovery_ignores_obsolete_pet_workspace(tmp_path, monkeypatch, platform, name):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("BANDORI_RUST_CHAT_EXE", raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    for profile in ("release", "debug"):
        stale = tmp_path / "native" / "pet_backend" / "target" / profile / name
        stale.parent.mkdir(parents=True)
        stale.touch()
    with pytest.raises(FileNotFoundError, match="native/chat/Cargo.toml"):
        native_chat.executable(tmp_path)
    for profile in ("debug", "release"):
        current = tmp_path / "native" / "chat" / "target" / profile / name
        current.parent.mkdir(parents=True)
        current.touch()
        assert native_chat.executable(tmp_path) == current.resolve()


@pytest.mark.parametrize("relative", [True, False])
def test_cargo_target_and_explicit_binary_are_authoritative(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("BANDORI_RUST_CHAT_EXE", raising=False)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "source"
    target = tmp_path / "另一个构建 目录"
    name = "bandori-chat.exe" if sys.platform == "win32" else "bandori-chat"
    default = root / "native" / "chat" / "target" / "release" / name
    default.parent.mkdir(parents=True)
    default.touch()
    monkeypatch.setenv("CARGO_TARGET_DIR", target.name if relative else str(target))
    with pytest.raises(FileNotFoundError):
        native_chat.executable(root)
    custom = target / "debug" / name
    custom.parent.mkdir(parents=True)
    custom.touch()
    assert native_chat.executable(root) == custom.resolve()
    override = tmp_path / "override.exe"
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(override))
    with pytest.raises(FileNotFoundError, match="BANDORI_RUST_CHAT_EXE"):
        native_chat.executable(root)
    override.touch()
    assert native_chat.executable(root) == override.resolve()


def test_source_modes_use_different_locks_and_same_executable(tmp_path, monkeypatch):
    from bandori_chat import chat_runtime
    from bandori_core import mapped_memory
    exe = tmp_path / "测试.exe"
    exe.touch()
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(exe))
    monkeypatch.setattr(native_chat, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(native_chat, "app_base_dir", lambda: tmp_path)
    monkeypatch.setattr(chat_runtime, "chat_lock_path", lambda: tmp_path / "main-chat.lock")
    monkeypatch.setattr(mapped_memory, "queue_file_path", lambda key: tmp_path / str(key))
    name, flags = native_chat.program_and_args(["--character", "a", "--headless"])
    compact, args = native_chat.program_and_args([], compact=True)
    assert name == compact == str(exe)
    assert flags[0] == "--chat" and "--headless" in flags
    assert args[0] == "--compact"
    assert flags[flags.index("--lock") + 1] != args[args.index("--lock") + 1]
    for option in ("--inbound", "--reliable-inbound", "--broadcast", "--control"):
        assert flags[flags.index(option) + 1] == args[args.index(option) + 1]


@pytest.mark.parametrize(("platform", "name"), [
    ("win32", "chat_process.exe"), ("linux", "chat_process"), ("darwin", "chat_process"),
])
def test_frozen_app_uses_bundled_chat_without_source_overrides(tmp_path, monkeypatch, platform, name):
    packaged = tmp_path / name
    packaged.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    override = tmp_path / "override.exe"
    override.touch()
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(override))
    assert native_chat.executable(tmp_path) == packaged.resolve()
    packaged.unlink()
    with pytest.raises(FileNotFoundError, match="Missing packaged"):
        native_chat.executable(tmp_path)


class TestChild(QObject):
    __test__ = False

    def __init__(self):
        super().__init__()
        self.sent = []

    def post(self, **frame):
        self.sent.append(frame)
        return True


@pytest.fixture()
def overlay():
    child = TestChild()
    child.runtime = SimpleNamespace(services=SimpleNamespace(
        roles={"a": {"instance": "pet"}},
        screen_instance=Mock(return_value="pet"),
        broadcast=Mock(),
        screen_conditions_changed=Mock(),
    ))
    proxy = native_chat.CompactProxy(child, "a")
    proxy.services._overlays = {"a": proxy}
    proxy.position(-200, 5, 80, 140)
    assert child.sent[-1]["command"] == "open"
    proxy.position(-190, 5, 80, 140)
    assert child.sent[-1]["command"] == "position"
    return proxy


def screen_context():
    return dict(request=8, user_key="u", character="a", instance="pet",
                deadline=time.monotonic() + 10, conv_id=13)


def test_hidden_draft_survives_idle_release_without_blocking_passive_messages(overlay):
    overlay.services.cfg = {}
    overlay.close = Mock()
    overlay.receive("state", {"visible": False, "draft": False, "parked": True})
    assert not overlay.screen_busy()
    overlay.release_if_unused()
    overlay.close.assert_not_called()
    overlay.receive("state", {"visible": False, "draft": False, "parked": False})
    overlay.idle.stop()
    overlay.release_if_unused()
    overlay.close.assert_called_once_with()


@pytest.mark.parametrize("code", ["presented", "history_failed", "changed", "timeout"])
def test_receipt_requires_matching_request_and_writes_before_broadcast(overlay, code):
    future = overlay.present_screen(screen_context(), "thought", lambda: None)
    assert isinstance(future, Future)
    overlay.receive("receipt", {"request": 7, "code": "presented"})
    assert not future.done()
    overlay.receive("receipt", {"request": 8, "code": code, "conv_id": 13})
    assert future.result() == code
    overlay.receive("receipt", {"request": 8, "code": code, "conv_id": 13})
    assert overlay.services.broadcast.call_count == int(code == "presented")


def test_replaced_pet_and_cancelled_request_cannot_publish(overlay):
    future = overlay.present_screen(screen_context(), "text", lambda: None)
    overlay.services.screen_instance.return_value = "other"
    overlay.receive("receipt", {"request": 8, "code": "presented"})
    assert future.result() == "changed"
    future = overlay.present_screen(screen_context(), "text", lambda: None)
    future.cancel()
    assert overlay.pending is None
    assert overlay.child.sent[-1]["command"] == "invalidate"
    overlay.services.broadcast.assert_not_called()


@pytest.fixture()
def gateway():
    child = TestChild()
    gate = Gateway(child, {"user_name": "u"})
    gate.server = SimpleNamespace(config={})
    assert gate.active_profile_key == user_key_from_config(gate.config)
    yield gate
    gate.server = None
    gate.close()


def test_remote_send_strips_attachments_source_and_tool_overrides(gateway):
    client = SimpleNamespace(device_id="phone", profile_key="u")
    params = {"text": "  hello  ", "_profile": "other", "mcp": True, "attachments": ["ignored"]}
    result = gateway.submit(client, {"method": "chat.send", "params": params})
    f = gateway.child.sent[-1]
    assert f["source"] == "android:phone"
    assert f["params"] == {"text": "hello", "_profile": "u"}
    gateway.receive({"kind": "response", "id": f["id"], "result": {"accepted": True}})
    assert result.result() == {"accepted": True}


def test_profile_switch_during_query_and_disallowed_methods(gateway):
    client = SimpleNamespace(device_id="phone", profile_key="u")
    result = gateway.submit(client, {"method": "state.get"})
    gateway.active_profile_key = "other"
    gateway.receive({"kind": "response", "id": gateway.child.sent[-1]["id"], "result": {"private": 1}})
    with pytest.raises(CompanionProtocolError, match="PROFILE_UNAVAILABLE"):
        result.result()
    assert not gateway.submit_hello(client).result()["profileAvailable"]
    gateway.active_profile_key = "u"
    with pytest.raises(CompanionProtocolError, match="METHOD_NOT_FOUND"):
        gateway.submit(client, {"method": "chat.interrupt"}).result()
    with pytest.raises(CompanionProtocolError, match="INVALID_TEXT"):
        gateway.submit(client, {"method": "chat.send", "params": {"text": "字" * 6000}}).result()
    assert len(gateway.child.sent) == 1


def test_plugin_actions_and_cancellation(gateway, monkeypatch):
    dispatch = Mock(return_value={"cancelled": True})
    monkeypatch.setattr(gateway.plugins, "dispatch_event", dispatch)
    gateway._plugin_event({"kind": "action", "plugin_id": "unregistered", "component_id": "button"})
    dispatch.assert_not_called()
    gateway._plugin_event({"kind": "before", "id": 3, "payload": {"text": "original"}})
    assert gateway.child.sent[-1]["cancelled"]
    dispatch.assert_called_once_with("chat.message.before", {"text": "original"})


@pytest.mark.parametrize("trigger,reply,expected", [
    ("!say", {"text": "OK"}, "OK"),
    ("/say", {"message": "OK"}, "OK"),
    ("!say", None, ""),
    ("!say", RuntimeError("private path"), "插件命令执行失败。"),
])
def test_managed_command_after_hook_uses_original_identity(gateway, trigger, reply, expected):
    bridge = gateway.plugins = Mock(available=True)
    bridge.contributions.side_effect = [[], [{"id": "p.id", "spec": {"name": "say", "triggers": "!say"}}], []]
    gateway._contributions()
    assert gateway.child.sent[-2] == {"kind": "contributions", "items": [], "hooks": True}
    bridge.dispatch_event.return_value = {"payload": {
        "text": f" {trigger} 你好 ", "attachments": [], "character": "forged", "group": False,
    }}
    bridge.invoke_contribution.side_effect = [reply]
    gateway._plugin_event({"kind": "before", "id": 8, "payload": {
        "text": "before hook", "attachments": [{"name": "removed"}], "character": "original", "group": True,
    }})
    bridge.invoke_contribution.assert_called_once_with("commands", "p.id", {
        "text": f"{trigger} 你好", "arguments": "你好", "character": "original", "group": True,
    })
    assert gateway.child.sent[-1]["payload"]["_command_reply"] == expected
    bridge.available = False
    gateway._contributions()
    assert not gateway.child.sent[-2]["hooks"] and not gateway.commands


@pytest.mark.parametrize("text,files,cancel", [
    ("/saymore", [], False), ("/say", [{"name": "file"}], False), ("/say", [], True),
])
def test_command_skips_partial_matches_attachments_and_cancelled_hooks(gateway, text, files, cancel):
    gateway.commands = [{"id": "p.id", "spec": {"name": "say"}}]
    bridge = gateway.plugins = Mock()
    bridge.dispatch_event.return_value = {"cancelled": cancel, "payload": {"_command_reply": "forged"}}
    gateway._plugin_event({"kind": "before", "id": 8, "payload": {"text": text, "attachments": files}})
    bridge.invoke_contribution.assert_not_called()
    assert "_command_reply" not in gateway.child.sent[-1].get("payload", {})
    assert gateway.child.sent[-1]["cancelled"] is cancel


@pytest.fixture()
def tool_gateway(gateway):
    bridge = gateway.plugins = Mock(available=True)
    bridge.plugin_admin.return_value = [
        {"id": name, "execution": "native" if name == "legacy" else "managed",
         "enabled": name != "off", "granted_permissions": {"llm": {"tools": name != "denied"}}}
        for name in ("p", "legacy", "off", "denied")
    ]
    bridge.tools = [
        {"id": key, "plugin_id": owner, "spec": {"name": name, "parameters": 42, "private": "omit"}}
        for key, owner, name in (
            ("p.id", "p", " weather "), ("overlap", "p", "weather"), ("bad", "p", "a b"),
            ("reserved", "p", "poke_user"), ("mcp", "p", "mcp__a__echo"),
            ("double", "p", "one"), ("double", "legacy", "two"),
            ("off", "off", "disabled"), ("legacy", "legacy", "legacy"), ("denied", "denied", "denied"),
        )
    ]
    bridge.contributions.side_effect = lambda kind, *args: bridge.tools if kind == "tools" else []
    gateway._contributions()
    assert gateway.child.sent[-1] == {"kind": "tools", "items": [{
        "id": "p.id", "plugin_id": "p", "spec": {
            "name": "weather", "description": "", "parameters": {"type": "object", "properties": {}},
        },
    }]}
    return gateway, dict(kind="tool_call", request=19, id="p.id", plugin_id="p",
                         user_key="u", arguments={"city": "上海"})


def test_managed_tool_result_is_correlated_and_disconnect_revokes_access(tool_gateway, application):
    gateway, call = tool_gateway
    bridge = gateway.plugins
    bridge.invoke_contribution.return_value = {"temperature": 20}
    gateway.receive(call)
    application.processEvents()
    bridge.invoke_contribution.assert_called_once_with("tools", "p.id", {"city": "上海"})
    assert gateway.child.sent[-1] == dict(kind="tool_result", request=19, result={"temperature": 20})
    bridge.available = False
    gateway._contributions()
    assert gateway.child.sent[-1] == dict(kind="tools", items=[])
    gateway._plugin_event(call)
    assert gateway.child.sent[-1] == dict(kind="tool_result", request=19, error="TOOL_UNAVAILABLE")
    assert bridge.invoke_contribution.call_count == 1


@pytest.mark.parametrize("failure", [
    "unknown", "plugin", "args", "profile", "removed", "permission", "replaced", "during", "error",
])
def test_managed_tool_rechecks_authorization_and_never_returns_sensitive_errors(tool_gateway, failure):
    gateway, call = tool_gateway
    bridge = gateway.plugins
    if failure == "unknown":
        call["id"] = "bad"
    elif failure == "plugin":
        call["plugin_id"] = "another"
    elif failure == "args":
        call["arguments"] = []
    elif failure == "profile":
        call["user_key"] = "old"
    elif failure == "removed":
        bridge.tools.clear()
    elif failure == "permission":
        bridge.plugin_admin.return_value[0]["granted_permissions"] = {}
    elif failure == "replaced":
        bridge.tools[0]["spec"]["name"] = "different"
    elif failure == "during":
        def change_profile(*args):
            gateway.config["user_name"] = "new"
            return "secret"
        bridge.invoke_contribution.side_effect = change_profile
    elif failure == "error":
        bridge.invoke_contribution.side_effect = RuntimeError("private key")
    gateway._plugin_event(call)
    assert gateway.child.sent[-1] == dict(kind="tool_result", request=19, error="TOOL_UNAVAILABLE")
    assert bridge.invoke_contribution.call_count == int(failure in ("error", "during"))


def test_android_state_requests_only_run_with_live_subscribers(gateway):
    sent = gateway.child.sent
    gateway._sync_state()
    assert not sent
    events = []
    gateway.event_ready.connect(lambda *args: events.append(args))
    gateway._clients(1)
    gateway._sync_state()
    gateway._sync_state()
    assert len(sent) == 1 and sent[0]["method"] == "state.get"
    state = {"messages": [{"content": "private"}], "streamingText": "ok"}
    gateway.receive({"kind": "response", "id": sent[0]["id"], "result": state})
    assert [e[0] for e in events] == ["state.changed", "generation.delta"]
    gateway._sync_state()
    gateway.receive({"kind": "response", "id": sent[1]["id"], "result": state})
    assert len(events) == 2
    gateway._sync_state()
    gateway._clients(0)
    gateway.receive({"kind": "response", "id": sent[-1]["id"], "result": {"streamingText": "late"}})
    gateway._sync_state()
    assert not gateway._timer.isActive() and gateway._last_state is None
    assert len(sent) == 3 and len(events) == 2


def test_companion_audio_only_reaches_issuing_device_once(gateway):
    gateway.config["tts_enabled"] = True
    gateway.config["llm_web_search_enabled"] = True
    caps = gateway._capabilities()
    assert caps["tts"] and caps["memory"] and caps["relationship"] and caps["actions"]
    assert not caps["webSearch"]
    client = SimpleNamespace(device_id="phone", profile_key="u")
    speech = []
    gateway.audio_ready.connect(lambda *args: speech.append(args))
    payload = {"conversationId": 2, "messageId": 9, "_stream": "not-trusted"}
    future = gateway.submit(client, {"method": "tts.replay", "params": payload})
    request = gateway.child.sent[-1]
    stream = request["params"]["_stream"]
    assert len(stream) == 32 and stream != payload["_stream"]
    gateway.receive({"kind": "response", "id": request["id"], "result": {"accepted": True}})
    assert future.result()["accepted"]
    packet = {"kind": "audio", "stream": "not-trusted", "device": "forged", "character": "a",
              "part": 0, "bytes": base64.b64encode(b"RIFF....WAVE").decode()}
    gateway.receive(packet)
    packet["stream"] = stream
    gateway.receive(packet)
    assert not speech
    packet.update(part=1, bytes="YQ==", last=True)
    gateway.receive(packet)
    gateway.receive(packet)
    assert len(speech) == 1 and speech[0][0] == "phone"
    assert speech[0][1]["nativeProfile"] == "u"
    assert speech[0][1]["audio"] == b"RIFF....WAVEa"


def wait_until(predicate, timeout_ms=4000):
    end = time.monotonic() + timeout_ms / 1000
    while not predicate() and time.monotonic() < end:
        loop = QEventLoop()
        QTimer.singleShot(10, loop.quit)
        loop.exec()
    assert predicate()


def test_qprocess_handles_fragmented_frames_and_eof(tmp_path, monkeypatch):
    # A child fixture verifies the parent path independently of the Slint renderer.
    script = tmp_path / "pipe.py"
    script.write_text(
        "import json,os,sys\n"
        "assert 'BANDORI_PLUGIN_COMPONENT_TOKEN' not in os.environ\n"
        "print(json.dumps(dict(kind='ready',compact=True)),flush=True)\n"
        "for line in sys.stdin.buffer:\n"
        "    f=json.loads(line)\n"
        "    if f['kind']=='shutdown': break\n"
        "    if f['command']=='show':\n"
        "        f.update(command='state',data=dict(visible=True,draft=True))\n"
        "        print(json.dumps(f),flush=True)\n", encoding="utf-8")
    services = QObject()
    services.cfg = {}
    services._overlays = {}
    services.roles = {"a": {"instance": "pet"}}
    services.screen_conditions_changed = Mock()
    children = OwnedProcesses(services)
    runtime = native_chat.RustChatRuntime(services, children)
    monkeypatch.setattr(native_chat, "program_and_args", lambda *a, **kw: (sys.executable, [str(script)]))
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "not-a-real-secret")
    proxy = runtime.overlay("a")
    services._overlays["a"] = proxy
    try:
        proxy.position(10, 20, 100, 200)
        proxy.show()
        wait_until(lambda: proxy.draft)
        assert proxy.screen_busy() and not proxy.screen_busy(protect_draft=False)
    finally:
        runtime.close()
        wait_until(lambda: runtime.compact is None)
    assert services._overlays == {}


@pytest.mark.parametrize("delegated", [False, True])
def test_only_delegated_instance_can_exit_without_a_handshake(monkeypatch, delegated):
    services = QObject()
    runtime = native_chat.RustChatRuntime(services, OwnedProcesses(services))
    failures = []
    runtime.launch_failed.connect(failures.append)
    frame = json.dumps({"kind": "delegated", "compact": False})
    script = f"print({frame!r})" if delegated else "pass"
    monkeypatch.setattr(native_chat, "program_and_args", lambda *a, **kw: (sys.executable, ["-c", script]))
    runtime.open_chat([])
    wait_until(lambda: runtime.chat is None)
    if delegated:
        assert not failures
    else:
        assert len(failures) == 1 and "startup handshake" in failures[0]


def test_private_chat_gateway_follows_only_the_current_radial_child(monkeypatch):
    from bandori_core import native_radial

    services = QObject()
    services.cfg = {}
    children = OwnedProcesses(services)
    runtime = services.rust_chat = native_chat.RustChatRuntime(services, children)
    radial = native_radial.RadialRuntime(services, children)
    menu = radial.child = native_radial.Child(radial)
    menu.commands = Mock()
    pipe = menu.process = Mock()
    pipe.bytesToWrite.return_value = 0
    written = []
    pipe.write.side_effect = lambda data: written.append(data) or len(data)
    monkeypatch.setattr("bandori_core.native_chat_gateway.PluginComponentBridge.connect", lambda *_: None)
    monkeypatch.setattr(native_chat, "program_and_args", Mock(side_effect=FileNotFoundError("missing chat")))
    failures = []
    runtime.launch_failed.connect(failures.append)

    def receive(kind, **data):
        pipe.canReadLine.side_effect = [True, False]
        pipe.readLine.return_value = kind.encode() + b"\t" + json.dumps(data).encode() + b"\n"
        menu.read(pipe)

    def sent():
        command, payload = written.pop().split(b"\t", 1)
        assert command == b"CHAT_FRAME" and payload.endswith(b"\n")
        return json.loads(payload)

    pipe.canReadLine.side_effect = [True, False]
    pipe.readLine.return_value = b"READY\n"
    menu.read(pipe)
    assert written.pop() == b'CHAT_CONFIG\t{"error": "missing chat"}\n'
    assert not failures
    receive("CHAT_ERROR", message="missing chat")
    assert failures == ["missing chat"]

    ready = {"kind": "ready", "compact": False}
    receive("CHAT_FRAME", generation=True, frame=ready)
    receive("CHAT_FRAME", generation=1, frame={"kind": "delegated", "compact": False})
    receive("CHAT_FRAME", generation=2, frame={"kind": "ready", "compact": True})
    assert runtime.chat is None
    tray = runtime.chat = native_chat.Child(runtime, compact=False)
    receive("CHAT_FRAME", generation=2, frame=ready)
    first = runtime.chat
    tray.receive({"kind": "delegated", "compact": False})
    tray.finished(tray.process)
    assert runtime.chat is first and failures == ["missing chat"]
    assert first.ready and first.process is None and first.gateway
    runtime.open_chat([], focus="香澄")
    assert sent() == {"generation": 2, "frame": {"kind": "focus", "character": "香澄"}}
    assert not first.post(kind="event", text="a" * native_chat.MAX_FRAME)
    pipe.bytesToWrite.return_value = 3 * native_chat.MAX_FRAME
    assert not first.post(kind="event")
    pipe.bytesToWrite.return_value = 0
    pending = first.gateway._send("plugin", "chat.info", {})
    assert sent()["generation"] == 2 and not pending.done()
    receive("CHAT_FRAME", generation=3, frame=ready)
    assert first.retired and pending.done()
    with pytest.raises(CompanionProtocolError, match="UNAVAILABLE"):
        pending.result()
    assert not first.post(kind="focus")
    second = runtime.chat
    receive("CHAT_EXIT", generation=2)
    receive("CHAT_FRAME", generation=2, frame=ready)
    assert runtime.chat is second and second is not first
    response = second.gateway._send("plugin", "chat.info", {})
    current = sent()
    frame = {"kind": "response", "id": current["frame"]["id"], "result": {"character": "香澄"}}
    receive("CHAT_FRAME", generation=2, frame=frame)
    assert current["generation"] == 3 and not response.done()
    receive("CHAT_FRAME", generation=3, frame=frame)
    assert response.result() == frame["result"]
    receive("CHAT_EXIT", generation=3)
    receive("CHAT_FRAME", generation=3, frame=ready)
    assert runtime.chat is None and second.retired and not written
    menu.commands.publish.assert_not_called()
    receive("CHAT_FRAME", generation=4, frame=ready)
    gateway = runtime.chat.gateway
    menu.stop()
    assert written.pop() == b"WAKE\n"
    assert sent() == {"generation": 4, "frame": {"kind": "shutdown"}}
    menu.commands.publish.assert_called_once_with("EXIT")
    menu.finished(pipe)
    assert gateway.closed and runtime.chat is radial.child is None
