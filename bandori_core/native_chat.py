"""Launch both modes of the native chat executable from the desktop controller.

The Rust program owns the UI, service calls and storage. Parent-only credentials
and authenticated Android/managed-plugin requests never enter the shared ring.
"""
import json
import os
import sys
import time
from concurrent.futures import Future
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal
from PySide6.QtGui import QGuiApplication

from bandori_audio.chat_libraries import configure_chat_audio
from bandori_core.process_utils import app_base_dir, app_data_dir

MAX_FRAME = 2 * 1024 * 1024


def executable(base_dir):
    root = Path(base_dir)
    suffix = ".exe" if sys.platform == "win32" else ""
    if getattr(sys, "frozen", False):
        packaged = root / ("chat_process" + suffix)
        if not packaged.is_file():
            raise FileNotFoundError(f"Missing packaged Rust chat executable: {packaged}. Reinstall the application.")
        return packaged.resolve()
    override = os.environ.get("BANDORI_RUST_CHAT_EXE")
    if override:
        if not Path(override).is_file():
            raise FileNotFoundError(f"Missing BANDORI_RUST_CHAT_EXE: {override}")
        return Path(override).resolve()
    name = "bandori-chat" + suffix
    # Relative CARGO_TARGET_DIR follows the caller's working directory, like Cargo.
    target = Path(os.environ.get("CARGO_TARGET_DIR") or root / "native" / "chat" / "target")
    for profile in ("release", "debug"):
        candidate = target / profile / name
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        f"Missing Rust chat executable in {target}. Run cargo build --locked "
        "--manifest-path native/chat/Cargo.toml -p bandori-chat"
    )


def program_and_args(args, *, compact=False):
    from bandori_chat.chat_runtime import chat_lock_path
    from bandori_core.ipc_bus import (
        ipc_broadcast_queue_key, ipc_control_queue_key, ipc_inbound_queue_key,
        ipc_reliable_inbound_queue_key,
    )
    from bandori_core.mapped_memory import queue_file_path
    base = app_base_dir()
    binary = executable(base)
    root = app_data_dir()
    lock = chat_lock_path()
    if compact:
        lock = lock.with_suffix(".compact.lock")
    flags = [
        "--compact" if compact else "--chat", "--stdio",
        "--parent-pid", str(os.getpid()), "--assets-root", str(base),
        "--root", str(root), "--lock", str(lock), *args,
    ]
    for flag, key in (
        ("--inbound", ipc_inbound_queue_key()),
        ("--reliable-inbound", ipc_reliable_inbound_queue_key()),
        ("--broadcast", ipc_broadcast_queue_key()),
        ("--control", ipc_control_queue_key()),
    ):
        flags.extend((flag, str(queue_file_path(key))))
    return str(binary), flags


def child_environment():
    """A directly launched Chat and one inherited through Radial need the same environment."""
    env = QProcessEnvironment.systemEnvironment()
    configure_chat_audio(env)
    # Only the parent gateway talks to the authenticated plugin supervisor.
    for key in ("BANDORI_PLUGIN_COMPONENT_TOKEN", "BANDORI_PLUGIN_RPC_TOKEN"):
        env.remove(key)
    return env


class Child(QObject):
    """One generation. Parent and child exchange bounded JSON lines via private pipes."""

    def __init__(self, runtime, *, compact, relay=None):
        super().__init__(runtime)
        self.runtime = runtime
        self.compact = compact
        self.relay = relay
        self.process = QProcess(self) if relay is None else None
        self.buffer = bytearray()
        self.ready = False
        self.retired = False
        self.proxies = {}
        self.gateway = None

    def start(self, args):
        program, arguments = program_and_args(args, compact=self.compact)
        process = self.process
        process.setProgram(program)
        process.setArguments(arguments)
        process.setWorkingDirectory(str(app_base_dir()))
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        process.setProcessEnvironment(child_environment())
        self.runtime.children.start(process, self.finished, stdout=self.read, request_stop=self.stop)

    def post(self, **frame):
        if self.retired:
            return False
        try:
            data = (json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            return False
        if len(data) > MAX_FRAME:
            return False
        if self.relay is not None:
            return self.relay(data)
        if self.process.bytesToWrite() + len(data) > 2 * MAX_FRAME:
            return False
        return self.process.write(data) == len(data)

    def read(self, process):
        self.buffer.extend(bytes(process.readAllStandardOutput()))
        while not self.retired:
            end = self.buffer.find(b"\n")
            if end < 0 and len(self.buffer) < MAX_FRAME:
                return
            if end < 0 or end >= MAX_FRAME:
                self.runtime.children.retire(process)
                return
            line = bytes(self.buffer[:end])
            del self.buffer[:end + 1]
            try:
                msg = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            self.receive(msg)

    def receive(self, msg):
        if self.retired or not isinstance(msg, dict):
            return
        kind = msg.get("kind")
        if kind == "delegated" and not self.ready and not self.compact and msg.get("compact") is False:
            # Another launcher won the instance lock and handled this request.
            self.retired = True
        elif kind == "ready" and msg.get("compact") is self.compact and not self.ready:
            self.ready = True
            if not self.compact:
                from bandori_core.native_chat_gateway import Gateway
                self.gateway = Gateway(self, self.runtime.services.cfg)
                self.gateway.start()
        elif kind == "compact" and self.compact and self.ready:
            char = msg.get("character")
            data = msg.get("data")
            if isinstance(char, str) and char in self.proxies and isinstance(data, dict):
                self.proxies[char].receive(msg.get("command"), data)
        elif self.gateway:
            self.gateway.receive(msg)

    def stop(self):
        if not self.retired:
            self.post(kind="shutdown")
            self.retired = True
            if self.process is not None:
                self.process.closeWriteChannel()

    def retire(self):
        if self.process is not None:
            self.runtime.children.retire(self.process)
        else:
            self.stop()

    def close_gateway(self):
        if self.gateway:
            gateway, self.gateway = self.gateway, None
            gateway.close()

    def finished(self, process):
        failed_start = not self.ready and not self.retired and not self.runtime.children.shutting_down
        self.retired = True
        self.close_gateway()
        self.relay = None
        if self.runtime.chat is self:
            self.runtime.chat = None
        if self.runtime.compact is self:
            self.runtime.compact = None
        services = self.runtime.services
        for char, proxy in self.proxies.items():
            if services._overlays.get(char) is proxy:
                services._overlays.pop(char)
            proxy.expire("presentation_failed")
        if failed_start:
            if process.error() == QProcess.ProcessError.FailedToStart:
                self.runtime.report_failure(f"Cannot start {process.program()}: {process.errorString()}", logged=True)
            else:
                self.runtime.report_failure(f"Rust chat exited before its startup handshake: {process.program()}")
        self.deleteLater()


class RustChatRuntime(QObject):
    launch_failed = Signal(str)

    def __init__(self, services, children):
        super().__init__(services)
        self.services = services
        self.children = children
        self.chat = None
        self.compact = None
        self._last_failure = None

    def report_failure(self, message, *, logged=False):
        # Multiple pets may request the same missing compact host in one tick.
        now = time.monotonic()
        if self._last_failure and self._last_failure[0] == message and now - self._last_failure[1] < 15:
            return
        self._last_failure = message, now
        if not logged:
            print(message, file=sys.stderr)
        self.launch_failed.emit(message)

    def _launch(self, args, *, compact):
        if self.children.shutting_down:
            return None
        child = Child(self, compact=compact)
        if compact:
            self.compact = child
        else:
            self.chat = child
        try:
            child.start(args)
        except Exception as exc:
            if compact:
                self.compact = None
            else:
                self.chat = None
            child.deleteLater()
            if isinstance(exc, OSError):
                self.report_failure(str(exc))
                return None
            raise
        return None if child.retired else child

    def adopt(self, relay):
        """Radial's Chat holds the instance lock. Attach services without another launch."""
        previous = self.chat
        if previous is not None:
            # A simultaneous tray launch can still be waiting for its delegated exit.
            previous.retire()
            previous.close_gateway()
        self.chat = Child(self, compact=False, relay=relay)
        return self.chat

    def open_chat(self, args, focus=""):
        if self.chat is not None and not self.chat.retired:
            if "--headless" not in args:
                self.chat.post(kind="focus", character=focus)
            return
        self._launch(args, compact=False)

    def overlay(self, char):
        if self.compact is None or self.compact.retired:
            if self._launch([], compact=True) is None:
                return None
        proxy = CompactProxy(self.compact, char)
        self.compact.proxies[char] = proxy
        return proxy

    def sync_settings(self):
        if self.chat and self.chat.gateway:
            self.chat.gateway.sync_settings()

    def close(self):
        for child in (self.chat, self.compact):
            if child is not None:
                child.retire()


class CompactProxy:
    """One role's routing state, without any Python window or message logic."""

    def __init__(self, child, character):
        self.child = child
        self.services = child.runtime.services
        self.char = character
        self.instance = None
        self.visible = self.busy = self.draft = self.parked = False
        self.pending = self.identity = None
        self.timer = QTimer(child)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.expire("timeout"))
        self.idle = QTimer(child)
        self.idle.setSingleShot(True)
        self.idle.setInterval(500)
        self.idle.timeout.connect(self.release_if_unused)

    def release_if_unused(self):
        if (not self.visible and not self.screen_busy() and not self.pending and not self.parked
                and not self.services.cfg.get("compact_ai_window_enabled", False)
                and self.services._overlays.get(self.char) is self):
            self.services._overlays.pop(self.char)
            self.close()

    def send(self, command, **data):
        return self.child.post(kind="compact", character=self.char, command=command, data=data)

    def position(self, x, y, w, h, *, screen=None):
        instance = self.services.roles.get(self.char, {}).get("instance", "")
        command = "open" if self.instance != instance else "position"
        if command == "open":
            self.expire("changed")
        geometry = {}
        if screen is not None:
            # Rust chooses the correct work area for each native PEER_POS.
            # Qt supplies logical monitor bounds at open and on layout changes.
            app = QGuiApplication.instance()
            outputs = sorted(app.screens(), key=lambda s: s != app.primaryScreen())
            geometry = {
                "origin": [screen.geometry().x(), screen.geometry().y()],
                "bounds": list(screen.availableGeometry().getRect()),
                "scale": screen.devicePixelRatio(),
                "screens": [
                    dict(geometry=s.geometry().getRect(), bounds=s.availableGeometry().getRect(),
                         scale=s.devicePixelRatio())
                    for s in outputs
                ],
            }
        if self.send(command, instance=instance, x=x, y=y, w=w, h=h, visible=self.visible, **geometry):
            self.instance = instance

    def receive(self, command, data):
        if self.services._overlays.get(self.char) is not self:
            return
        if command == "state":
            if "instance" in data and data["instance"] != self.instance:
                return
            old = self.busy, self.draft
            self.visible = bool(data.get("visible"))
            self.busy = bool(data.get("busy"))
            self.draft = bool(data.get("draft"))
            # Only the Rust process owns the text. A hidden draft keeps it
            # alive but must not block the next passive message.
            self.parked = bool(data.get("parked"))
            if (self.busy, self.draft) != old:
                self.services.screen_conditions_changed.emit()
            if not self.visible:
                self.idle.start()
        elif command == "receipt" and self.pending:
            ctx, future = self.pending
            if data.get("request") != ctx["request"]:
                return
            self.timer.stop()
            self.pending = None
            if future.done():
                return
            code = data.get("code")
            if ctx.get("cancel") or self.services.screen_instance(self.char) != ctx["instance"]:
                code = "changed"
            if code not in ("presented", "history_failed", "changed", "busy", "timeout", "presentation_failed"):
                code = "presentation_failed"
            if code in ("presented", "history_failed"):
                conv = data.get("conv_id", ctx.get("conv_id"))
                self.identity = (ctx["user_key"], self.char, conv)
                if code == "presented":
                    self.services.broadcast("SCREEN_HISTORY\t" + json.dumps({
                        "character": self.char, "user_key": ctx["user_key"], "conv_id": conv,
                    }))
            future.set_result(code)
            if not self.visible:
                self.idle.start()

    def present_screen(self, ctx, text, position):
        if self.pending or self.screen_busy():
            return "busy"
        position()
        remaining = int((ctx["deadline"] - time.monotonic()) * 1000)
        if remaining <= 0:
            return "timeout"
        future = Future()
        self.pending = ctx, future
        future.add_done_callback(lambda done: self.expire("cancelled") if done.cancelled() else None)
        self.timer.start(remaining)
        if not self.send("present", request=ctx["request"], instance=ctx["instance"], user_key=ctx["user_key"],
                         conv_id=ctx.get("conv_id"), text=text, expires_ms=int(time.time() * 1000) + remaining):
            self.expire("presentation_failed")
        return future

    def expire(self, code):
        if self.pending:
            self.timer.stop()
            ctx, future = self.pending
            self.pending = None
            self.send("invalidate", request=ctx["request"])
            if not future.done():
                future.set_result(code)

    def screen_busy(self, protect_draft=True):
        return self.busy or (protect_draft and self.draft)

    def conversation_left(self, identity):
        if self.identity == identity:
            self.invalidate_screen_history()

    def settings_changed(self, data, user):
        if (data.get("screen_awareness_enabled") is False
                or (self.identity and self.identity[0] != user)
                or (self.pending and self.pending[0]["user_key"] != user)):
            self.invalidate_screen_history()
        if data.get("compact_ai_window_auto_hide") is False and self.services.cfg.get("compact_ai_window_enabled"):
            self.show()

    def invalidate_screen_history(self):
        self.expire("changed")
        self.identity = None
        self.send("invalidate")

    def isVisible(self):
        return self.visible

    def show(self):
        self.visible = True
        self.send("show")

    reveal = show

    def apply_compact_setting(self, enabled):
        if enabled:
            if not self.services.cfg.get("compact_ai_window_auto_hide", False):
                self.show()
        else:
            # The active bubble can retain a draft or a task in reply mode.
            # Wait for its state event before retiring the process.
            self.send("hide")
            self.idle.start()

    def reset_position_offset(self):
        self.send("reset_position")

    def set_pet_hovered(self, inside, *, reveal):
        self.send("hover", inside=inside, reveal=reveal)

    def apply_ai_event(self, event):
        self.child.post(kind="compact", character=self.char, command="event", data=event)

    def close(self):
        self.expire("changed")
        self.send("close")
        self.child.proxies.pop(self.char, None)
        self.timer.deleteLater()
        self.idle.deleteLater()
        if not self.child.proxies:
            self.child.runtime.children.retire(self.child.process)
