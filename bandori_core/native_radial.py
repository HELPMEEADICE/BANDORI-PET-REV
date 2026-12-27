"""One lazily started radial process for all pets.

Only the parent writes the mapped command queue. Each successful write has a
matching pipe wakeup and consumes one slot until the child confirms the read.
Return events use the private stdout pipe so there is no event ring to overrun
or timer polling hidden windows.
"""
from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import time
import uuid

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication

from bandori_core import native_chat
from bandori_core.ipc_bus import RADIAL_SLOT_COUNT, RADIAL_SLOT_SIZE, radial_command_queue_key
from bandori_core.mapped_memory import queue_file_path
from bandori_core.process_utils import app_base_dir
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue


def executable(base_dir):
    root = Path(base_dir)
    name = "bandori-radial.exe" if sys.platform == "win32" else "bandori-radial"
    if getattr(sys, "frozen", False):
        binary = root / name
        if not binary.is_file():
            raise FileNotFoundError(f"Missing packaged radial menu: {binary}. Reinstall the application.")
        return binary.resolve()
    override = os.environ.get("BANDORI_RUST_RADIAL_EXE")
    if override:
        if not Path(override).is_file():
            raise FileNotFoundError(f"Missing BANDORI_RUST_RADIAL_EXE: {override}")
        return Path(override).resolve()
    target = Path(os.environ.get("CARGO_TARGET_DIR") or root / "native" / "chat" / "target")
    for profile in ("release", "debug"):
        binary = target / profile / name
        if binary.is_file():
            return binary.resolve()
    raise FileNotFoundError(
        f"Missing Rust radial menu in {target}. Run cargo build --release --locked "
        "--manifest-path native/chat/Cargo.toml -p bandori-radial"
    )


def program_and_args(key):
    return str(executable(app_base_dir())), [
        "--parent-pid", str(os.getpid()), "--commands", str(queue_file_path(key)),
    ]


def desktop_snapshot():
    """Keep the native click unchanged. Rust maps it inside the selected output."""
    app = QGuiApplication.instance()
    if not isinstance(app, QGuiApplication):
        return {}
    primary = app.primaryScreen()
    screens = sorted(app.screens(), key=lambda s: s != primary)
    point = QCursor.pos()
    return {
        "screens": [
            dict(name=s.name(), geometry=s.geometry().getRect(),
                 available=s.availableGeometry().getRect(), scale=s.devicePixelRatio())
            for s in screens
        ],
        "cursor": [point.x(), point.y()],
    }


@dataclass
class Session:
    request_id: int
    actions: set[str]
    opened: bool = False
    closed: bool = False
    acted: bool = False


class Child(QObject):
    """All callbacks and request IDs belong to this specific child generation."""

    def __init__(self, runtime):
        super().__init__(runtime)
        self.runtime = runtime
        self.process = QProcess(self)
        self.commands = None
        self.ready = self.retired = False
        self.pending = deque()
        self.inflight = 0
        self.sessions = {}
        self.chat = None
        self.chat_generation = -1
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.setInterval(10000)
        self.deadline.timeout.connect(lambda: self.fail("Rust radial menu did not respond."))

    def start(self):
        key = radial_command_queue_key("radial-" + uuid.uuid4().hex)
        program, arguments = program_and_args(key)
        self.commands = SharedMemoryLineQueue.create(
            key, slot_count=RADIAL_SLOT_COUNT, slot_size=RADIAL_SLOT_SIZE,
        )
        self.process.setProgram(program)
        self.process.setArguments(arguments)
        self.process.setWorkingDirectory(str(app_base_dir()))
        self.process.setProcessEnvironment(native_chat.child_environment())
        self.deadline.start()
        self.runtime.children.start(self.process, self.finished, stdout=self.read, request_stop=self.stop)

    def fail(self, message):
        if not self.retired:
            self.runtime.children.retire(self.process)
            self.runtime.report_failure(message)

    def _configure_chat(self):
        # Program paths and service traffic are private. The mapped menu queue
        # only carries display context, never an executable or a service frame.
        try:
            program, args = native_chat.program_and_args([])
            config = {"program": program, "args": args}
        except (OSError, RuntimeError) as exc:
            # Keep the other actions usable. Rust reports this on a chat click.
            config = {"error": str(exc)}
        data = b"CHAT_CONFIG\t" + json.dumps(config).encode("ascii") + b"\n"
        if self.process.write(data) != len(data):
            self.fail("Cannot configure Chat in Rust radial menu.")

    def _post_chat(self, generation, line):
        if self.retired or generation != self.chat_generation or self.chat is None:
            return False
        # Wrap an already bounded, encoded line without re-encoding the payload.
        data = b'CHAT_FRAME\t{"generation":%d,"frame":' % generation + line[:-1] + b"}\n"
        if self.process.bytesToWrite() + len(data) > 2 * (native_chat.MAX_FRAME + 1024):
            return False
        return self.process.write(data) == len(data)

    def _disconnect_chat(self):
        if self.chat is not None:
            chat, self.chat = self.chat, None
            chat.finished(None)

    def _chat_event(self, kind, data):
        runtime = self.runtime.services.rust_chat
        if kind == b"CHAT_ERROR":
            if isinstance(data.get("message"), str):
                runtime.report_failure(data["message"])
            return
        generation = data.get("generation")
        if type(generation) is not int or not 0 <= generation < 2**64:
            return
        if kind == b"CHAT_EXIT":
            if generation == self.chat_generation:
                self._disconnect_chat()
            return
        frame = data.get("frame")
        if kind != b"CHAT_FRAME" or not isinstance(frame, dict):
            return
        if frame.get("kind") == "ready":
            if generation <= self.chat_generation or frame.get("compact") is not False:
                return
            self._disconnect_chat()
            self.chat_generation = generation
            self.chat = runtime.adopt(lambda line: self._post_chat(generation, line))
        if generation == self.chat_generation and self.chat:
            self.chat.receive(frame)

    def post(self, command, **payload):
        if self.retired or self.runtime.children.shutting_down:
            return False
        try:
            line = command + "\t" + json.dumps(
                dict(payload, version=1), ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            )
            if len(line.encode("utf-8")) > RADIAL_SLOT_SIZE:
                raise ValueError(f"command exceeds {RADIAL_SLOT_SIZE} bytes")
        except (ValueError, TypeError, RecursionError) as exc:
            self.runtime.report_failure(f"Invalid radial menu payload: {exc}")
            return False
        self.pending.append(line)
        self.flush()
        return not self.retired

    def flush(self):
        if not self.ready or self.retired or self.runtime.children.shutting_down:
            return
        # Publish a complete batch before waking the reader. Waiting for its
        # last ACK before the next batch avoids contending for the file lock.
        # The final slot always remains free for EXIT.
        if not self.inflight and self.pending:
            self.inflight = min(len(self.pending), RADIAL_SLOT_COUNT - 1)
            for _ in range(self.inflight):
                if not self.commands.publish(self.pending.popleft()):
                    self.fail(f"Cannot publish radial command: {self.commands.last_publish_error}")
                    return
            wake = b"WAKE\n" * self.inflight
            if self.process.write(wake) != len(wake):
                self.fail("Cannot wake Rust radial menu.")
                return
        if self.inflight and not self.deadline.isActive():
            self.deadline.start()

    def read(self, process):
        while not self.retired and process.canReadLine():
            line = bytes(process.readLine()).rstrip(b"\r\n")
            if line == b"READY" and not self.ready:
                self.ready = True
                self.deadline.stop()
                self._configure_chat()
                self.flush()
            elif line == b"ACK" and self.inflight:
                self.inflight -= 1
                self.deadline.stop()
                self.flush()
            elif self.ready and not self.runtime.children.shutting_down:
                if len(line) > native_chat.MAX_FRAME + 1024:
                    continue
                kind, _, raw = line.partition(b"\t")
                try:
                    data = json.loads(raw)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if kind.startswith(b"CHAT_") and isinstance(data, dict):
                    self._chat_event(kind, data)
                else:
                    self.receive(kind, data)

    def receive(self, kind, data):
        if (self.retired or not isinstance(data, dict)
                or type(data.get("version")) is not int or data["version"] != 1):
            return
        char = data.get("character_id")
        session = self.sessions.get(char) if isinstance(char, str) else None
        if (not session or session.closed or type(data.get("request_id")) is not int
                or data["request_id"] != session.request_id):
            return
        if kind == b"STATE":
            if data.get("state") == "OPEN":
                session.opened = True
            elif data.get("state") == "CLOSED":
                session.closed = True
            return
        if not session.opened:
            return
        if kind == b"ACT" and not session.acted:
            action = data.get("action")
            if isinstance(action, str) and action in session.actions:
                # Dispatch can enter a nested Qt event loop for a plugin hook.
                session.acted = True
                self.runtime.services.menu_action(char, action, session)
        elif kind == b"LOCK" and type(data.get("locked")) is bool:
            # A center flip can reach its midpoint during the item's dismiss
            # animation. It still belongs to this session until CLOSED.
            self.runtime.services.menu_lock(data["locked"])

    def stop(self):
        if self.retired:
            return
        if self.chat:
            self.chat.stop()
        self.retired = True
        self.deadline.stop()
        self.pending.clear()
        if self.commands.publish("EXIT"):
            self.process.write(b"WAKE\n")
        self.process.closeWriteChannel()

    def finished(self, process):
        failed = not self.ready and not self.retired and not self.runtime.children.shutting_down
        self.retired = True
        self.deadline.stop()
        self.commands.close()
        self._disconnect_chat()
        if self.runtime.child is self:
            self.runtime.child = None
        if failed:
            if process.error() == QProcess.ProcessError.FailedToStart:
                self.runtime.report_failure(f"Cannot start {process.program()}: {process.errorString()}", logged=True)
            else:
                self.runtime.report_failure(f"Rust radial menu exited before READY: {process.program()}")
        self.deleteLater()


class RadialRuntime(QObject):
    launch_failed = Signal(str)
    screens_changed = Signal()

    def __init__(self, services, children):
        super().__init__(services)
        self.services = services
        self.children = children
        self.child = None
        self.sequence = 0
        self._last_failure = None
        self._closed = False
        self._relayout_pending = False
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            for screen in app.screens():
                self._watch_screen(screen)
            app.screenAdded.connect(self._watch_screen)
            app.screenRemoved.connect(self._schedule_relayout)
            app.primaryScreenChanged.connect(self._schedule_relayout)

    def _watch_screen(self, screen):
        screen.geometryChanged.connect(self._schedule_relayout)
        screen.availableGeometryChanged.connect(self._schedule_relayout)
        screen.logicalDotsPerInchChanged.connect(self._schedule_relayout)
        screen.physicalDotsPerInchChanged.connect(self._schedule_relayout)
        self._schedule_relayout()

    def _active(self):
        return self.child is not None and any(not s.closed for s in self.child.sessions.values())

    def _schedule_relayout(self):
        if not self._relayout_pending:
            self._relayout_pending = True
            QTimer.singleShot(0, self, self._relayout)

    def _relayout(self):
        self._relayout_pending = False
        self.screens_changed.emit()
        if self._active():
            self.child.post("SCREENS", **desktop_snapshot())

    def report_failure(self, message, *, logged=False):
        now = time.monotonic()
        if self._last_failure and self._last_failure[0] == message and now - self._last_failure[1] < 15:
            return
        self._last_failure = message, now
        if not logged:
            print(message, file=sys.stderr)
        self.launch_failed.emit(message)

    def show(self, char, payload):
        if self._closed or self.children.shutting_down:
            return
        if self.child is None:
            child = self.child = Child(self)
            try:
                child.start()
            except (OSError, RuntimeError) as exc:
                if self.child is child:
                    if child.commands:
                        child.commands.close()
                    self.child = None
                    child.deleteLater()
                self.report_failure(str(exc))
                return
        child = self.child
        if child is None or child.retired:
            return
        self.sequence += 1
        data = dict(payload, **desktop_snapshot(), character_id=char, request_id=self.sequence)
        geometry = data.get("screen_geometry")
        if not (isinstance(geometry, (tuple, list)) and len(geometry) == 4
                and all(type(v) is int and -(2**31) <= v < 2**31 for v in geometry)
                and geometry[2] > 0 and geometry[3] > 0):
            data.pop("screen_geometry", None)
        if child.post("SHOW", **data):
            child.sessions[char] = Session(
                self.sequence, {item["action"] for item in data["items"] if item.get("enabled", True)}
            )

    def dismiss(self, char, *, drop=False):
        child = self.child
        if child and (session := child.sessions.get(char)):
            session.closed = True
            if drop:
                child.sessions.pop(char)
            child.post("DROP" if drop else "CLOSE", character_id=char, request_id=session.request_id)

    def sync_locked(self, locked):
        if self._active():
            self.child.post("SYNC", locked=bool(locked))

    def close(self):
        self._closed = True
        if self.child:
            self.children.retire(self.child.process)
