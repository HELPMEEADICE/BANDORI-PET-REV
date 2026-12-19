"""Authenticated RPC adapters in the desktop process for one Rust chat generation.

The existing TLS server owns credentials, pairing and device revocation. The
plugin supervisor continues to check permissions. Only bounded, explicitly
routed requests are sent to the native process over a private child pipe.
"""
import base64
from collections import Counter
from concurrent.futures import Future
from dataclasses import dataclass, field
import logging
import re
import time
import uuid

from PySide6.QtCore import QEventLoop, QObject, QTimer, Signal, Slot

from bandori_companion.companion_controller import CompanionController, CompanionProtocolError, PROTOCOL_VERSION
from bandori_core.relationship_memory import user_key_from_config
from plugin_system.bridge import PluginComponentBridge
from plugin_system.registry import permission_allowed

_SERVICES = {
    "chat.info": "chat.read",
    "chat.send": "chat.send",
    "chat.message.local": "chat.write",
    "chat.interrupt": "chat.control",
}
_REMOTE_METHODS = {
    "state.get", "history.list", "history.messages", "chat.select", "chat.new",
    "chat.send", "chat.stop", "chat.retry", "history.delete_conversation", "tts.replay",
}
_TIMEOUT_MS = 3500
_MAX_PENDING = 64
_MAX_AUDIO = 16 * 1024 * 1024
_BUILTIN_TOOLS = {
    "web_search", "web_fetch", "continue_conversation", "create_alarm",
    "start_pomodoro", "poke_user",
}


@dataclass
class _Audio:
    key: str
    device: str
    profile: str
    sequence: int
    part: int = 0
    content: bytearray = field(default_factory=bytearray)


def _fail(future, code):
    if not future.done():
        future.set_exception(CompanionProtocolError(code))


class Gateway(QObject):
    request_received = Signal(object, object, object)
    event_ready = Signal(str, object, object)
    audio_ready = Signal(str, object)
    client_count_changed = Signal(int)

    def __init__(self, child, config):
        super().__init__(child)
        self.child = child
        self.config = config
        self.active_profile_key = user_key_from_config(config)
        self.request_received.connect(self._android)
        self.client_count_changed.connect(self._clients)
        self.plugins = PluginComponentBridge("chat", self)
        self.plugins.contributions_changed.connect(self._contributions)
        self.plugins.connected_changed.connect(self._contributions)
        self.server = None
        self.port = None
        self.closed = False
        self.pending = {}
        self.sequence = 0
        self.buttons = {}
        self.commands = []
        self.tools = {}
        self._last_state = None
        self._last_stream = ""
        self._polling = False
        self._audio = None
        self._timer = QTimer(self)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._sync_state)

    def start(self):
        for name, permission in _SERVICES.items():
            self.plugins.register_service(name, lambda data, n=name: self._plugin_call(n, data),
                                          permission=permission)
        self.plugins.connect()
        self.sync_settings()

    def sync_settings(self):
        if self.closed:
            return
        profile = user_key_from_config(self.config)
        if self.active_profile_key != profile:
            self.active_profile_key = profile
            self._audio = None
            self._last_state = None
            self._last_stream = ""
            self.event_ready.emit("profile.changed", {"profileAvailable": False}, None)
        enabled = bool(self.config.get("companion_enabled", False))
        if not self.config.get("tts_enabled", False):
            self._audio = None
        port = max(1024, min(65535, int(self.config.get("companion_port", 38474) or 38474)))
        if self.server and (not enabled or port != self.port):
            self._stop_server()
        if self.server:
            self.server.revalidate_clients()
            self.event_ready.emit("capabilities.changed", self._capabilities(), None)
        elif enabled:
            from bandori_companion.companion_server import CompanionServer
            from bandori_core.config_manager import ConfigManager
            # The network thread must not reload or write the main UI's config snapshot.
            self.server = CompanionServer(self, ConfigManager())
            self.port = port
            self.server.start()

    def _stop_server(self):
        if self.server:
            server, self.server = self.server, None
            self._audio = None
            self._timer.stop()
            self.event_ready.disconnect(server.publish_event)
            self.audio_ready.disconnect(server.publish_audio)
            server.stop()

    def close(self):
        self.closed = True
        self._timer.stop()
        self.plugins.close()
        for future in list(self.pending.values()):
            _fail(future, "UNAVAILABLE")
        self.pending.clear()
        self._stop_server()

    def _send(self, source, method, params):
        future = Future()
        if self.closed or len(self.pending) >= _MAX_PENDING:
            _fail(future, "BUSY")
            return future
        self.sequence += 1
        key = self.sequence
        self.pending[key] = future
        sent = self.child.post(kind="request", id=key, source=source, method=method,
                               params=params, expires_ms=int(time.time() * 1000) + _TIMEOUT_MS)
        if not sent:
            self.pending.pop(key, None)
            _fail(future, "UNAVAILABLE")
        else:
            QTimer.singleShot(_TIMEOUT_MS, self, lambda: self._timeout(key))
        return future

    def _timeout(self, key):
        future = self.pending.pop(key, None)
        if future is not None:
            _fail(future, "TIMEOUT")

    def _plugin_call(self, name, data):
        if name not in _SERVICES:
            raise ValueError("unknown chat service")
        future = self._send("plugin", name, data if isinstance(data, dict) else {})
        if not future.done():
            loop = QEventLoop()
            future.add_done_callback(lambda _: loop.quit())
            loop.exec()
        if not future.done():
            raise RuntimeError("chat service disconnected")
        return future.result()

    def _contributions(self, *_):
        if self.closed:
            return
        try:
            available = self.plugins.available
            items = self.plugins.contributions("ui", "chat_action") if available else []
            self.commands = self.plugins.contributions("commands") if available else []
            self.buttons = {(str(i["plugin_id"]), str(i["id"])): i.get("spec", {}) for i in items}
            # Commands can be the only contribution, without any action buttons.
            self.child.post(kind="contributions", items=items, hooks=available)
        except Exception:
            logging.exception("Could not update managed chat actions")
        self.tools = {}
        try:
            tools = self._managed_tools()
        except Exception:
            logging.warning("Could not fetch managed chat tools")
            tools = {}
        if self.child.post(kind="tools", items=list(tools.values())):
            self.tools = tools
        elif tools:
            self.child.post(kind="tools", items=[])

    def _managed_tools(self):
        if not self.plugins.available:
            return {}
        registrations = self.plugins.contributions("tools")
        if not registrations:
            return {}
        allowed = {
            p["id"] for p in self.plugins.plugin_admin("list", timeout_ms=2000)
            if p.get("enabled") and p.get("execution") == "managed"
            and permission_allowed(p.get("granted_permissions"), "llm.tools")
        }
        # invoke_contribution resolves an ID across all plugins. An ambiguous
        # registration must never be advertised, even if one owner is disabled.
        counts = Counter(c.get("id") for c in registrations)
        seen = set(_BUILTIN_TOOLS)
        tools = {}
        for item in registrations:
            key, plugin, spec = item.get("id"), item.get("plugin_id"), item.get("spec")
            if (not isinstance(key, str) or not key or counts[key] != 1 or plugin not in allowed
                    or not isinstance(spec, dict)):
                continue
            name = str(spec.get("name") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in seen or name.startswith("mcp__"):
                continue
            seen.add(name)
            params = spec.get("parameters")
            tools[key] = {"id": key, "plugin_id": plugin, "spec": {
                "name": name, "description": str(spec.get("description") or ""),
                "parameters": params if isinstance(params, dict) else {"type": "object", "properties": {}},
            }}
        return tools

    def _tool_call(self, msg):
        request, key, args = msg.get("request"), msg.get("id"), msg.get("arguments")
        if type(request) is not int or not 0 <= request < 1 << 64:
            return
        advertised = self.tools.get(key) if isinstance(key, str) else None

        def current():
            return (not self.closed and self.plugins.available
                    and msg.get("user_key") == self.active_profile_key == user_key_from_config(self.config)
                    and self.tools.get(key) is advertised)

        try:
            # Supervisor RPC runs a nested Qt event loop. Check profile and
            # registration on both sides of each call, including disconnects.
            if (advertised and msg.get("plugin_id") == advertised["plugin_id"]
                    and isinstance(args, dict) and current()
                    and self._managed_tools().get(key) == advertised and current()):
                result = self.plugins.invoke_contribution("tools", key, args)
                if current() and self.child.post(kind="tool_result", request=request, result=result):
                    return
        except Exception:
            # A plugin exception can contain tokens and other sensitive data.
            pass
        if not self.closed:
            self.child.post(kind="tool_result", request=request, error="TOOL_UNAVAILABLE")

    def receive(self, msg):
        if self.closed:
            return
        kind = msg.get("kind")
        if kind == "response":
            key = msg.get("id")
            future = self.pending.pop(key, None) if type(key) is int else None
            if future is not None and not future.done():
                if msg.get("error"):
                    _fail(future, str(msg["error"])[:100])
                else:
                    future.set_result(msg.get("result"))
        elif kind == "audio":
            self._audio_frame(msg)
        elif kind in ("action", "before", "notify", "tool_call"):
            # Keep QProcess readyRead non-reentrant during nested plugin RPC.
            QTimer.singleShot(0, self, lambda: self._plugin_event(msg))

    def _audio_frame(self, msg):
        # No device or profile is accepted from the child. The parent binds
        # a random stream id to the original authenticated request.
        audio = self._audio
        if (not audio or msg.get("stream") != audio.key or not self.server
                or self.active_profile_key != audio.profile or not self.config.get("tts_enabled", False)):
            return
        try:
            if type(msg.get("part")) is not int or msg["part"] != audio.part:
                raise ValueError
            chunk = base64.b64decode(msg.get("bytes", ""), validate=True)
            if not chunk or len(chunk) > 256 * 1024 or len(audio.content) + len(chunk) > _MAX_AUDIO:
                raise ValueError
            audio.content.extend(chunk)
            audio.part += 1
            if msg.get("last") is not True:
                return
            if audio.content[:4] != b"RIFF" or audio.content[8:12] != b"WAVE":
                raise ValueError
        except (TypeError, ValueError):
            self._audio = None
            self.event_ready.emit("tts.error", {"sequence": audio.sequence, "message": "TTS_UNAVAILABLE"}, audio.device)
            return
        self._audio = None
        self.audio_ready.emit(audio.device, {
            "streamId": audio.key, "chunkSequence": 0, "characterId": msg.get("character", ""),
            "mediaType": "audio/wav", "audio": bytes(audio.content),
            "nativeSequence": audio.sequence, "nativeProfile": audio.profile,
        })

    def _plugin_command(self, text, original):
        for command in self.commands:
            spec = command.get("spec") if isinstance(command, dict) else None
            if not isinstance(spec, dict) or not command.get("id"):
                continue
            triggers = spec.get("triggers", [])
            if isinstance(triggers, str):
                triggers = [triggers]
            elif not isinstance(triggers, list):
                triggers = []
            name = str(spec.get("name") or "").strip()
            if name:
                triggers = [*triggers, "/" + name]
            match = next((t for t in triggers if isinstance(t, str) and t and
                          (text == t or text.startswith(t + " "))), None)
            if match is None:
                continue
            # Only the supervisor can resolve and authorize a command callback.
            # Hooks can edit text, but cannot select another character or group.
            try:
                reply = self.plugins.invoke_contribution("commands", str(command["id"]), {
                    "text": text, "arguments": text[len(match):].strip(),
                    "character": original.get("character", ""), "group": bool(original.get("group")),
                })
            except Exception:
                # A matched command must never fall through to a model request.
                return "插件命令执行失败。"
            if isinstance(reply, dict):
                reply = reply.get("text", reply.get("message", ""))
            return str(reply or "")
        return None

    def _before(self, msg):
        original = msg["payload"]
        result = self.plugins.dispatch_event("chat.message.before", original)
        if result.get("cancelled"):
            self.child.post(kind="before_result", id=msg.get("id"), cancelled=True)
            return
        patch = result.get("payload", {})
        payload = dict(original)
        payload.pop("_command_reply", None)
        if isinstance(patch, dict):
            if isinstance(patch.get("text"), str):
                payload["text"] = patch["text"]
            if isinstance(patch.get("attachments"), list):
                payload["attachments"] = patch["attachments"]
        text = str(payload.get("text") or "").strip()
        if text and not payload.get("attachments"):
            reply = self._plugin_command(text, original)
            if reply is not None:
                # The empty string also marks a handled command with no reply.
                payload["_command_reply"] = reply
        self.child.post(kind="before_result", id=msg.get("id"), cancelled=False, payload=payload)

    def _plugin_event(self, msg):
        if self.closed:
            return
        kind = msg["kind"]
        if kind == "tool_call":
            self._tool_call(msg)
            return
        try:
            if kind == "before" and isinstance(msg.get("payload"), dict):
                self._before(msg)
            elif kind == "action":
                key = str(msg.get("plugin_id", "")), str(msg.get("component_id", ""))
                if key not in self.buttons or not self.buttons[key].get("enabled", True):
                    return
                payload = {"plugin_id": key[0], "component_id": key[1], "character": msg.get("character", "")}
                result = self.plugins.dispatch_event("chat.action.before", payload)
                if not result.get("cancelled"):
                    self.plugins.notify_event("chat.action", result.get("payload", payload))
            elif kind == "notify" and msg.get("event") in {
                "chat.message.sent", "chat.message.received", "llm.response.received",
                "tts.audio.ready", "tts.playback.finished", "asr.result.received",
            }:
                self.plugins.notify_event(msg["event"], msg.get("payload"))
        except Exception:
            if kind == "before":
                self.child.post(kind="before_result", id=msg.get("id"), cancelled=True)
            logging.exception("Managed chat event failed")

    def submit(self, client, request):
        future = Future()
        self.request_received.emit(client, request, future)
        return future

    def submit_hello(self, client):
        return self.submit(client, {"method": "__session_hello__"})

    def _capabilities(self):
        caps = CompanionController._capabilities(self)
        # The remote service applies memory, relationship and motion effects
        # after saving a response. Web tools stay unavailable to devices.
        caps["webSearch"] = False
        return caps

    @Slot(object, object, object)
    def _android(self, client, request, future):
        if future.done():
            return
        if self.closed or not self.server:
            _fail(future, "UNAVAILABLE")
            return
        method = request.get("method")
        hello = method == "__session_hello__"
        params = request.get("params", {})
        if not isinstance(params, dict):
            _fail(future, "INVALID_PARAMS")
            return
        if client.profile_key != self.active_profile_key:
            if hello:
                future.set_result(self._hello(False, CompanionController._unavailable_state()))
            else:
                _fail(future, "PROFILE_UNAVAILABLE")
            return
        if not hello and method not in _REMOTE_METHODS:
            _fail(future, "METHOD_NOT_FOUND")
            return
        if method == "chat.send":
            text = params.get("text")
            if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8", "surrogatepass")) > 16 * 1024:
                _fail(future, "INVALID_TEXT")
                return
            # Never forward a device-provided origin, attachment or tool list.
            params = {"text": text.strip()}
        params = {k: v for k, v in params.items() if not k.startswith("_")}
        stream = None
        if method in {"chat.send", "chat.retry", "tts.replay"} and self.config.get("tts_enabled", False):
            stream = _Audio(uuid.uuid4().hex, client.device_id, client.profile_key, self.sequence + 1)
            params["_stream"] = stream.key
        forwarded = self._send(
            "android:" + client.device_id, "state.get" if hello else method,
            {**params, "_profile": client.profile_key},
        )

        def done(result):
            if future.done():
                return
            if self.closed or client.profile_key != self.active_profile_key or not self.server:
                _fail(future, "PROFILE_UNAVAILABLE")
            elif result.exception():
                future.set_exception(result.exception())
            else:
                if stream and isinstance(result.result(), dict) and result.result().get("accepted") is True:
                    self._audio = stream
                future.set_result(self._hello(True, result.result()) if hello else result.result())

        forwarded.add_done_callback(done)

    def _hello(self, available, state):
        return {"protocolVersion": PROTOCOL_VERSION, "profileAvailable": available,
                "desktopInstanceId": self.server.config.get("companion_instance_id", ""),
                "capabilities": self._capabilities(), "state": state}

    @Slot(int)
    def _clients(self, count):
        if count and not self.closed and self.server:
            self._timer.start()
        else:
            self._timer.stop()
            self._last_state = None
            self._last_stream = ""
            self._audio = None

    def _sync_state(self):
        if self._polling or not self.server or not self._timer.isActive():
            return
        profile = self.active_profile_key
        self._polling = True
        future = self._send("android:state", "state.get", {"_profile": profile})

        def done(result):
            self._polling = False
            if (self.closed or result.exception() or profile != self.active_profile_key
                    or not self._timer.isActive() or not isinstance(result.result(), dict)):
                return
            state = result.result()
            stable = {k: v for k, v in state.items() if k != "streamingText"}
            if stable != self._last_state:
                self._last_state = stable
                self.event_ready.emit("state.changed", state, None)
            stream = state.get("streamingText", "")
            if stream != self._last_stream:
                self._last_stream = stream
                self.event_ready.emit("generation.delta", {
                    "conversationId": state.get("conversationId"), "text": stream,
                    "isGenerating": state.get("isGenerating", False),
                }, None)

        future.add_done_callback(done)
