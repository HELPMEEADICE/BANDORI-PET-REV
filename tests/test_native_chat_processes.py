"""Real Rust dual-process contract test. Set BANDORI_CHAT_TEST_EXE to the built binary.

Runs with isolated assets, settings, database, IPC rings and a loopback SSE fixture.
The opt-in test briefly opens two compact windows on the test desktop.
"""
from contextlib import contextmanager, ExitStack
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from unittest.mock import Mock
import wave

import pytest


EXE = os.getenv("BANDORI_CHAT_TEST_EXE")
PACKAGED_NAME = "chat_process.exe" if os.name == "nt" else "chat_process"
pytestmark = pytest.mark.skipif(not EXE, reason="Set BANDORI_CHAT_TEST_EXE to run the native desktop test")
TIMEOUT = 10


def silence():
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0" * (300 * 1024))
    return output.getvalue()


def eventually(predicate):
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.03)
    pytest.fail("Timed out waiting for native chat state")


@contextmanager
def model_fixture():
    requests = Queue()
    finish = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.put((self.path, request))
            self.send_response(200)
            if self.path == "/v1/voice/":
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(silence())
                return
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            data = {"choices": [{"delta": {"content": "<think>internal</think>收到啦[smile]"}}]}
            if (any(t["function"]["name"] == "weather" for t in request.get("tools", []))
                    and request["messages"][-1]["role"] != "tool"):
                call = {"id": "tool-test", "index": 0, "type": "function",
                        "function": {"name": "weather", "arguments": json.dumps({"city": "上海"})}}
                data = {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}
            self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
            self.wfile.flush()
            if finish.wait(TIMEOUT):
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                except OSError:  # The first request is deliberately cancelled.
                    pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests, finish
        finally:
            finish.set()
            server.shutdown()
            thread.join(TIMEOUT)


class Native:
    def __init__(self, stack, root, queues, compact):
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.upper().startswith(("BANDORI_", "SLINT_")) and not k.upper().endswith("_PROXY")
        }
        self.env.update(NO_PROXY="*", SLINT_BACKEND="winit-femtovg-wgpu")
        mode = "compact" if compact else "chat"
        lock = "chat.compact.lock" if compact else "chat.lock"
        self.argv = [
            str(root / PACKAGED_NAME), "--" + mode, "--stdio", "--parent-pid", str(os.getpid()),
            "--assets-root", str(root), "--root", str(root), "--lock", str(root / lock),
        ]
        if not compact:
            self.argv.extend(["--headless", "--character", "a", "--start-private-chat"])
        for key in queues:
            self.argv.extend(["--" + key, str(root / key)])
        self.log = stack.enter_context(tempfile.TemporaryFile())
        self.process = subprocess.Popen(
            self.argv, cwd=root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.frames = Queue()
        self.deferred = []
        self.seq = 0
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()
        stack.callback(self.close)
        assert self.wait(kind="ready")["compact"] is compact

    def _receive(self):
        try:
            for line in self.process.stdout:
                self.frames.put(json.loads(line))
        finally:
            self.frames.put(None)

    def send(self, **msg):
        self.process.stdin.write((json.dumps(msg) + "\n").encode())
        self.process.stdin.flush()

    def compact(self, character, command, **data):
        self.send(kind="compact", character=character, command=command, data=data)

    def wait(self, **wanted):
        def matches(frame):
            return all(frame.get(key) == value for key, value in wanted.items())

        for i, frame in enumerate(self.deferred):
            if matches(frame):
                return self.deferred.pop(i)
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                frame = self.frames.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                break
            if frame is None:
                break
            if matches(frame):
                return frame
            self.deferred.append(frame)
        self.log.seek(0)
        pytest.fail(f"Missing {wanted}, status {self.process.poll()}, stderr {self.log.read()[-1500:]!r}")

    def wait_state(self, character, **wanted):
        while True:
            data = self.wait(kind="compact", character=character, command="state")["data"]
            if all(data.get(key) == value for key, value in wanted.items()):
                return data

    def request(self, method, *, source="android:test", profile="one", before=None, **params):
        self.seq += 1
        if source.startswith("android:"):
            params["_profile"] = profile
        self.send(kind="request", source=source, id=self.seq, method=method, params=params,
                  expires_ms=int(time.time() * 1000) + 8000)
        if before is not None:
            hook = self.wait(kind="before")
            assert hook["payload"]["text"] == params["text"]
            self.send(kind="before_result", id=hook["id"], **before)
        return self.wait(kind="response", id=self.seq)

    def close(self):
        try:
            if self.process.poll() is None:
                if not self.process.stdin.closed:
                    self.process.stdin.close()
                self.process.wait(timeout=TIMEOUT)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=TIMEOUT)
            self.reader.join(timeout=TIMEOUT)
            self.process.stdout.close()
            self.process.stdin.close()


def test_dual_process_chat_and_compact(tmp_path, monkeypatch):
    from bandori_chat import chat_runtime
    from bandori_core._pet_ipc import NativeQueue

    with ExitStack() as stack:
        shutil.copy2(Path(EXE).resolve(strict=True), tmp_path / PACKAGED_NAME)
        monkeypatch.setattr(chat_runtime, "chat_lock_path", lambda: tmp_path / "chat.lock")
        url, requests, finish = stack.enter_context(model_fixture())
        config = {
            "character": "a", "models": [{"character": "a"}, {"character": "b"}],
            "user_profiles": [{"key": "one"}, {"key": "two"}], "active_user_profile": "one",
            "screen_awareness_enabled": True, "companion_enabled": True,
            "llm_api_url": url, "llm_model_id": "offline", "llm_custom_system_prompt": "test-only",
        }
        settings = tmp_path / "config.json"
        settings.write_text(json.dumps(config), encoding="utf-8")
        queues = {}
        for name in ["inbound", "reliable-inbound", "broadcast", "control"]:
            queues[name] = NativeQueue.create(tmp_path / name, 64, 4096)
            stack.callback(queues[name].close)

        def publish(line):
            assert queues["control"].publish(json.dumps({"sender": "main", "line": line}))

        def inbound():
            lines, dropped, error = queues["reliable-inbound"].read_batch(None)
            assert not dropped and not error
            return [json.loads(line)["line"] for line in lines]

        chat = Native(stack, tmp_path, queues, compact=False)
        assert chat.request("chat.info", source="plugin")["result"]["character"] == "a"
        compact = Native(stack, tmp_path, queues, compact=True)
        assert chat.process.pid != compact.process.pid
        duplicate = subprocess.run(chat.argv, cwd=tmp_path, env=chat.env, input=b"", capture_output=True,
                                   timeout=TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert duplicate.returncode == 0 and b'"ready"' not in duplicate.stdout
        if os.name == "nt":
            assert chat_runtime.chat_window_is_active()
        registered = inbound()
        assert "REGISTER\tCHAT\ta" in registered
        assert "REGISTER\tCOMPACT\t" in registered
        assert chat.request("state.get", profile="two")["error"] == "PROFILE_UNAVAILABLE"
        assert chat.request("chat.message.local", text="private")["error"] == "METHOD_NOT_FOUND"
        assert chat.request("chat.new", characterId="unknown")["error"] == "INVALID_CHARACTER"
        # Android cannot inherit a registered desktop tool, even when retrying.
        chat.send(kind="tools", items=[{"id": "p.tool", "plugin_id": "p", "spec": {"name": "weather"}}])
        assert chat.request("chat.send", text="你好")["result"]["accepted"]
        path, body = requests.get(timeout=TIMEOUT)
        assert path == "/v1/chat/completions" and body["model"] == "offline"
        assert "tools" not in body
        eventually(lambda: chat.request("state.get")["result"]["streamingText"] == "收到啦")
        assert chat.request("chat.send", text="second")["error"] == "BUSY"
        assert chat.request("chat.stop")["result"]["stopped"]
        eventually(lambda: not chat.request("state.get")["result"]["isGenerating"])
        finish.set()
        assert chat.request("chat.retry")["result"]["accepted"]
        _, retry = requests.get(timeout=TIMEOUT)
        assert "tools" not in retry
        eventually(lambda: not chat.request("state.get")["result"]["isGenerating"])
        assert chat.request("chat.retry")["error"] == "NOT_RETRYABLE"
        chat.send(kind="tools", items=[])
        chat.send(kind="contributions", items=[], hooks=True)
        chat.request("chat.send", source="plugin", text="discard", before={"cancelled": True})
        command = {"payload": {"text": "/say hello", "_command_reply": "local reply"}}
        chat.request("chat.send", source="plugin", text="/say hello", before=command)
        assert not chat.request("chat.info", source="plugin")["result"]["busy"]
        assert requests.empty()
        modified = {"payload": {"text": "已修改", "attachments": []}}
        chat.request("chat.send", source="plugin", text="original", before=modified)
        _, body = requests.get(timeout=TIMEOUT)
        assert "已修改" in str(body["messages"]) and "original" not in str(body["messages"])
        assert chat.wait(kind="notify", event="chat.message.received")["payload"]["text"] == "收到啦"
        eventually(lambda: not chat.request("state.get")["result"]["isGenerating"])
        state = chat.request("state.get")["result"]
        assert [m["content"] for m in state["messages"]] == ["你好", "收到啦", "已修改", "收到啦"]
        assert "internal" not in str(state) and "test-only" not in str(state)
        conv_id = int(state["conversationId"])
        replay = dict(conversationId=conv_id, messageId=state["messages"][-1]["id"], _stream="a" * 32)
        assert chat.request("tts.replay", **replay)["error"] == "TTS_UNAVAILABLE"
        config.update(tts_enabled=True, tts_preset="irodori", tts_api_url=url + "/voice")
        settings.write_text(json.dumps(config), encoding="utf-8")
        publish('SETTINGS\t["tts_enabled","tts_api_url","tts_preset"]')
        assert chat.request("tts.replay", **dict(replay, messageId=state["messages"][0]["id"]))["error"] == "INVALID_MESSAGE"
        assert chat.request("tts.replay", **replay)["result"]["accepted"]
        voice_path, voice = requests.get(timeout=TIMEOUT)
        assert voice_path == "/v1/voice/" and voice["text"] == "收到啦"
        wave_parts = [chat.wait(kind="audio", stream=replay["_stream"], part=i) for i in (0, 1)]
        assert not wave_parts[0]["last"] and wave_parts[1]["last"]
        assert b"".join(base64.b64decode(frame["bytes"], validate=True) for frame in wave_parts) == silence()
        history = inbound()
        assert "ACTION\ta\tsmile" in history
        assert any(line.startswith("CHAT_INTERACTION\t") for line in history)
        for line in history:
            if line.startswith("SCREEN_HISTORY\t"):
                publish(line)

        for role in ("a", "b"):
            compact.compact(role, "open", instance=role, x=500, y=300, w=120, h=100, visible=False)
            compact.wait_state(role, visible=False, busy=False)
        compact.compact("b", "show")
        compact.compact("b", "event", state="thinking", text="本地状态")
        compact.wait_state("b", visible=True, busy=True)
        compact.compact("b", "event", state="idle")
        compact.wait_state("b", visible=True, busy=False)

        def present(request, **changes):
            data = dict(request=request, instance="a", user_key="one", conv_id=conv_id, text="屏幕气泡",
                        expires_ms=int(time.time() * 1000) + 8000)
            data.update(changes)
            compact.compact("a", "present", **data)
            reply = compact.wait(kind="compact", command="receipt", character="a")["data"]
            assert reply["request"] == request
            return reply["code"]

        assert present(1, user_key="two") == "changed"
        assert present(2, instance="stale") == "changed"
        assert present(3, expires_ms=1) == "timeout"
        assert present(4) == "presented"
        compact.wait_state("a", visible=True)
        publish("SCREEN_HISTORY\t" + json.dumps({"character": "a", "user_key": "one", "conv_id": conv_id}))
        assert chat.request("history.messages", conversationId=conv_id)["result"]["items"][-1]["content"] == "屏幕气泡"
        assert chat.request("history.list")["result"]["items"][0]["id"] == str(conv_id)
        assert chat.request("chat.new", characterId="b")["result"]["characterId"] == "b"
        assert chat.request("chat.select", conversationId=conv_id)["result"]["characterId"] == "a"
        config["active_user_profile"] = "two"
        settings.write_text(json.dumps(config), encoding="utf-8")
        assert chat.request("state.get")["error"] == "PROFILE_UNAVAILABLE"
        publish('SETTINGS\t["active_user_profile"]')
        eventually(lambda: "result" in chat.request("state.get", profile="two"))
        assert chat.request("history.messages", profile="two", conversationId=conv_id)["error"] == "NOT_FOUND"
        assert chat.request("history.delete_conversation", profile="two", conversationId=conv_id)["error"] == "NOT_FOUND"
        compact.wait_state("a", visible=False)
        config.update(active_user_profile="one", tts_enabled=False)
        settings.write_text(json.dumps(config), encoding="utf-8")
        publish('SETTINGS\t["active_user_profile","tts_enabled"]')
        eventually(lambda: "result" in chat.request("state.get"))
        assert chat.request("history.delete_conversation", conversationId=conv_id)["result"]["messages"] == []
        assert chat.request("history.messages", conversationId=conv_id)["error"] == "NOT_FOUND"
        assert requests.empty()
        chat.send(kind="shutdown")
        assert chat.process.wait(timeout=TIMEOUT) == 0
        if os.name == "nt":
            assert not (tmp_path / "chat.lock").exists()
            assert chat_runtime.chat_window_is_active()
        publish("SHUTDOWN")
        assert compact.process.wait(timeout=TIMEOUT) == 0
        with sqlite3.connect(tmp_path / "data.db") as db:
            assert db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (conv_id,)).fetchone()[0] == 0
        if os.name == "nt":
            assert not (tmp_path / "chat.compact.lock").exists()
            assert not chat_runtime.chat_window_is_active()


def test_real_controller_pipes_and_compact_future(tmp_path, monkeypatch):
    from PySide6.QtCore import QCoreApplication, QObject, Signal
    from PySide6.QtWidgets import QApplication

    from bandori_chat import chat_runtime
    from bandori_core import mapped_memory, native_chat
    from bandori_core._pet_ipc import NativeQueue
    from bandori_core.owned_processes import OwnedProcesses

    class Services(QObject):
        screen_conditions_changed = Signal()

        def __init__(self, cfg):
            super().__init__()
            self.cfg = cfg
            self.roles = {"a": {"instance": "pet"}}
            self._overlays = {}
            self.history = []

        def screen_instance(self, _char):
            return "pet"

        def broadcast(self, line):
            self.history.append(line)

    app = QCoreApplication.instance() or QApplication([])

    def wait_for(predicate):
        def polling():
            app.processEvents()
            return predicate()
        eventually(polling)

    binary = tmp_path / PACKAGED_NAME
    shutil.copy2(Path(EXE).resolve(strict=True), binary)
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(binary))
    monkeypatch.setenv("SLINT_BACKEND", "winit-femtovg-wgpu")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("BANDORI_PLUGIN_RPC_NAME", raising=False)
    monkeypatch.delenv("BANDORI_PLUGIN_COMPONENT_TOKEN", raising=False)
    monkeypatch.setattr(chat_runtime, "chat_lock_path", lambda: tmp_path / "chat.lock")
    monkeypatch.setattr(native_chat, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(native_chat, "app_base_dir", lambda: tmp_path)
    monkeypatch.setattr(mapped_memory, "queue_file_path", lambda key: tmp_path / key)
    cfg = {"user_name": "guest", "screen_awareness_enabled": True, "companion_enabled": False}
    services = Services(cfg)
    owner = OwnedProcesses(services)
    runtime = native_chat.RustChatRuntime(services, owner)
    with ExitStack() as stack:
        url, requests, finish = stack.enter_context(model_fixture())
        cfg.update(llm_api_url=url, llm_model_id="offline", llm_custom_system_prompt="test-only")
        (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        _, args = native_chat.program_and_args([])
        for key in ("--inbound", "--reliable-inbound", "--broadcast", "--control"):
            queue = NativeQueue.create(Path(args[args.index(key) + 1]), 64, 4096)
            stack.callback(queue.close)
        try:
            runtime.open_chat(["--character", "a", "--headless"])
            wait_for(lambda: runtime.chat and runtime.chat.ready and runtime.chat.gateway)
            gateway = runtime.chat.gateway
            assert gateway.server is None and not gateway._timer.isActive()
            assert gateway._plugin_call("chat.info", {})["character"] == "a"
            bridge = gateway.plugins = Mock(available=True)
            bridge.contributions.side_effect = [[], [{"id": "p.id", "spec": {"name": "local"}}], []]
            bridge.dispatch_event.return_value = {"payload": {"text": "/local 你好"}}
            bridge.invoke_contribution.return_value = {"message": "local-only"}
            gateway._contributions()
            assert gateway._plugin_call("chat.send", {"text": "rewritten"})["ok"]
            bridge.invoke_contribution.assert_called_once_with("commands", "p.id", {
                "text": "/local 你好", "arguments": "你好", "character": "a", "group": False,
            })
            assert not gateway._plugin_call("chat.info", {})["busy"]
            proxy = services._overlays["a"] = runtime.overlay("a")
            ctx = dict(character="a", user_key="guest", request=7, instance="pet",
                       conv_id=None, deadline=time.monotonic() + TIMEOUT)
            receipt = proxy.present_screen(ctx, "临时消息", lambda: proxy.position(300, 200, 100, 100))
            wait_for(receipt.done)
            assert receipt.result() == "presented"
            assert len(services.history) == 1
            payload = json.loads(services.history[0].split("\t", 1)[1])
            assert payload["character"] == "a" and payload["user_key"] == "guest"
            assert isinstance(payload["conv_id"], int)
            proxy.invalidate_screen_history()
            wait_for(lambda: runtime.compact is None)
            assert services._overlays == {}
            assert requests.empty()
            finish.set()
            bridge.contributions.side_effect = lambda kind, *args: [
                {"id": "p.tool", "plugin_id": "p", "spec": {"name": "weather"}},
            ] if kind == "tools" else []
            bridge.plugin_admin.return_value = [{
                "id": "p", "execution": "managed", "enabled": True, "granted_permissions": {"llm": {"tools": True}},
            }]
            bridge.dispatch_event.return_value = {"payload": {}}
            bridge.invoke_contribution.reset_mock()
            bridge.invoke_contribution.return_value = {"temperature": 20}
            gateway._contributions()
            assert gateway._plugin_call("chat.send", {"text": "天气"})["ok"]
            wait_for(lambda: requests.qsize() == 2)
            bridge.invoke_contribution.assert_called_once_with("tools", "p.tool", {"city": "上海"})
            initial, replay = requests.get_nowait()[1], requests.get_nowait()[1]
            assert "p.tool" not in str(initial)
            assert any(t["function"]["name"] == "weather" for t in initial["tools"])
            result = replay["messages"][-1]
            assert result["role"] == "tool" and result["tool_call_id"] == "tool-test"
            assert json.loads(result["content"]) == {"temperature": 20}
            wait_for(lambda: not gateway._plugin_call("chat.info", {})["busy"])
        finally:
            runtime.close()
            wait_for(lambda: runtime.chat is None and runtime.compact is None)
