"""Controller/queue tests and the shared desktop host integration contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from PySide6.QtCore import QCoreApplication, QPoint, QRect
from PySide6.QtWidgets import QApplication

from bandori_core import native_radial as radial
from bandori_core.mapped_memory import queue_file_path
from bandori_core.owned_processes import OwnedProcesses
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue
from bandori_ui.native_pet_services import NativePetServices


@pytest.fixture(scope="module")
def application():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QCoreApplication.instance() or QApplication([])


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_source_and_frozen_discovery(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    monkeypatch.delenv("BANDORI_RUST_RADIAL_EXE", raising=False)
    name = "bandori-radial.exe" if platform == "win32" else "bandori-radial"
    with pytest.raises(FileNotFoundError, match="native/chat/Cargo.toml -p bandori-radial"):
        radial.executable(tmp_path)
    for profile in ("debug", "release"):
        path = tmp_path / "native" / "chat" / "target" / profile / name
        path.parent.mkdir(parents=True)
        path.touch()
        assert radial.executable(tmp_path) == path.resolve()
    monkeypatch.chdir(tmp_path)
    target = Path("编译 目录")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    binary = target / "debug" / name
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert radial.executable(tmp_path) == binary.resolve()
    override = tmp_path / "custom"
    monkeypatch.setenv("BANDORI_RUST_RADIAL_EXE", str(override))
    with pytest.raises(FileNotFoundError, match="BANDORI_RUST_RADIAL_EXE"):
        radial.executable(tmp_path)
    override.touch()
    assert radial.executable(tmp_path) == override
    monkeypatch.setattr(sys, "frozen", True)
    with pytest.raises(FileNotFoundError, match="Reinstall"):
        radial.executable(tmp_path)
    (tmp_path / name).touch()
    assert radial.executable(tmp_path) == tmp_path / name


def test_snapshot_keeps_primary_first_and_mixed_dpi_offsets(monkeypatch):
    def screen(name, x, scale):
        return SimpleNamespace(name=lambda: name, geometry=lambda: QRect(x, -100, 1280, 720),
                               availableGeometry=lambda: QRect(x, -100, 1280, 680), devicePixelRatio=lambda: scale)

    first, second = screen("first", 0, 1), screen("second", -2560, 2)
    app = Mock(spec=radial.QGuiApplication, screens=lambda: [second, first], primaryScreen=lambda: first)
    monkeypatch.setattr(radial.QGuiApplication, "instance", lambda: app)
    monkeypatch.setattr(radial.QCursor, "pos", lambda: QPoint(-300, 120))
    payload = radial.desktop_snapshot()
    assert payload["cursor"] == [-300, 120]
    assert payload["screens"][0]["name"] == "first"
    assert payload["screens"][1] == dict(name="second", geometry=(-2560, -100, 1280, 720),
                                        available=(-2560, -100, 1280, 680), scale=2)


class Peer:
    """Drive the real mapped ring while controlling the pipe and child lifetime."""

    shutting_down = False
    process = None
    generation = 0

    def start(self, process, finished, *, stdout, request_stop):
        assert self.process is None
        self.process = process
        self.generation += 1
        self.finish = finished
        self.stop = request_stop
        self.stdout = stdout
        self.buffer = bytearray()
        self.wakes = []
        self.chat_config = None
        process.write = self.write
        process.closeWriteChannel = Mock()
        process.canReadLine = lambda: b"\n" in self.buffer
        process.readLine = self.read_line
        self.queue = SharedMemoryLineQueue.attach(process.arguments()[0], start_at_tail=False)

    def write(self, data):
        if data.startswith(b"CHAT_CONFIG\t"):
            assert self.chat_config is None and not self.wakes
            self.chat_config = json.loads(data.partition(b"\t")[2])
        else:
            self.wakes.append(data)
        return len(data)

    def read_line(self):
        end = self.buffer.index(b"\n") + 1
        line = self.buffer[:end]
        del self.buffer[:end]
        return line

    def emit(self, data):
        self.buffer.extend(data)
        self.stdout(self.process)

    def event(self, command, char, request, **data):
        frame = dict(data, character_id=char, request_id=request)
        frame.setdefault("version", 1)
        self.emit(command.encode() + b"\t" + json.dumps(frame, ensure_ascii=False).encode() + b"\n")

    def read(self):
        commands = self.queue.read_available()
        assert b"".join(self.wakes) == b"WAKE\n" * len(commands)
        self.wakes.clear()
        return [(kind, json.loads(data)) for kind, data in (line.split("\t", 1) for line in commands)]

    def retire(self, process):
        assert process is self.process
        self.stop()
        self.process = None
        self.queue.close()
        self.finish(process)


@pytest.fixture
def service(application, monkeypatch, tmp_path):
    monkeypatch.setattr(radial, "program_and_args", lambda key: ("radial", [key]))
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *_: None)
    monkeypatch.setattr("bandori_ui.native_pet_services.app_base_dir", lambda: tmp_path)
    owner = Peer()
    cfg = Mock(get={}.get)
    services = NativePetServices(application, cfg, Mock(), Mock(), Mock(), owner)
    services.configure_models([dict(character="愛音"), dict(character="bob", pet_mode="pixel")])
    yield services, owner
    services.close()
    services.deleteLater()


def test_lazy_start_flood_before_ready_and_idle_after_ack(service):
    svc, peer = service
    assert svc.rust_radial.child is None
    for i in range(200):
        svc.show_menu("愛音" if i % 2 else "bob", {"x": -i, "y": 3, "screen_geometry": []})
    child = svc.rust_radial.child
    assert peer.generation == 1 and child.deadline.isActive()
    peer.emit(b"REA")
    assert not peer.read()
    peer.emit(b"DY\r\n")
    commands = []
    while child.inflight:
        batch = peer.read()
        assert 0 < len(batch) < peer.queue.slot_count
        commands.extend(batch)
        peer.emit(b"ACK\n" * len(batch))
    assert not child.pending and not child.deadline.isActive() and not peer.queue.dropped_messages
    assert len(commands) == 200
    assert peer.chat_config and ("program" in peer.chat_config or "error" in peer.chat_config)
    for i, (kind, data) in enumerate(commands):
        assert kind == "SHOW" and data["version"] == 1 and data["request_id"] == i + 1
        assert data["character_id"] == ("愛音" if i % 2 else "bob") and data["x"] == -i
        assert "screen_geometry" not in data
        assert "program" not in data["chat"] and "args" not in data["chat"]
        assert data["chat"]["group_characters"] == ["愛音", "bob"]
        assert not data["chat"]["hook"]
        assert [item["action"] for item in data["items"]] == ["chat", "costume", "motion"] + ([] if i % 2 else ["pixel"])


def test_exit_slot_survives_stalled_consumer(service):
    svc, peer = service
    for _ in range(50):
        svc.show_menu("愛音", {})
    peer.emit(b"READY\n")
    child = svc.rust_radial.child
    child.stop()
    batch = peer.queue.read_available()
    assert len(batch) == peer.queue.slot_count and batch[-1] == "EXIT"
    assert peer.queue.dropped_messages == 0 and child.retired and not child.pending
    assert not child.post("CLOSE", character_id="愛音", request_id=50)
    peer.process.closeWriteChannel.assert_called_once()


def test_role_session_routing_rejects_stale_actions_and_duplicate_events(service):
    svc, peer = service
    svc.open_chat = Mock()
    svc._toggle_pixel = Mock()
    svc.show_menu("愛音", {})
    svc.show_menu("bob", {})
    svc.show_menu("愛音", {})
    peer.emit(b"READY\n")
    peer.event("STATE", "bob", 2, state="OPEN")
    peer.event("STATE", "愛音", 3, state="OPEN")
    peer.event("STATE", "愛音", 1, state="CLOSED")
    for char, req in [("愛音", 1), ("bob", 3), ("愛音", 2), ("bob", True), ("bob", 2.0)]:
        peer.event("ACT", char, req, action="chat")
        peer.event("LOCK", char, req, locked=True)
    peer.event("ACT", "bob", 2, version=2, action="chat")
    peer.event("ACT", "愛音", 3, action="pixel")
    svc.cfg.save.assert_not_called()
    svc.open_chat.assert_not_called()
    svc._toggle_pixel.assert_not_called()
    peer.event("ACT", "bob", 2, action="pixel")
    peer.event("ACT", "bob", 2, action="pixel")
    peer.event("ACT", "愛音", 3, action="costume")
    svc._toggle_pixel.assert_called_once_with("bob")
    svc.open_chat.assert_not_called()
    svc.open_settings.assert_called_once_with("OPEN_SETTINGS\tcostumes\t愛音")
    svc.show_menu("愛音", {})
    peer.event("STATE", "愛音", 4, state="OPEN")
    peer.event("ACT", "愛音", 4, action="motion")
    control, = svc.broadcast.call_args.args
    assert json.loads(control.split("\t")[1]) == {"command": "motion", "character": "愛音"}
    svc.show_menu("bob", {})
    svc._toggle_pixel = Mock()
    peer.event("STATE", "bob", 5, state="OPEN")
    peer.event("ACT", "bob", 5, action="pixel")
    svc._toggle_pixel.assert_called_once_with("bob")


def test_lock_persistence_sync_and_relayout_only_while_visible(service):
    svc, peer = service
    svc.show_menu("bob", {})
    peer.emit(b"READY\n")
    peer.event("STATE", "bob", 1, state="OPEN")
    peer.event("LOCK", "bob", 1, locked=True)
    svc.cfg.save.assert_called_once_with(patch={"drag_locked": True})
    svc.broadcast.assert_called_once_with('SETTINGS\t{"drag_locked": true}')
    svc.handle_line(svc.broadcast.call_args.args[0])
    svc.cfg.save.return_value = False
    peer.event("LOCK", "bob", 1, locked=True)
    assert svc.broadcast.call_count == 1
    for _ in range(10):
        svc.rust_radial._schedule_relayout()
    QCoreApplication.processEvents()
    peer.emit(b"ACK\n")
    show, sync, rollback, screens = peer.read()
    assert show[0] == "SHOW" and screens[0] == "SCREENS"
    assert sync == ("SYNC", {"version": 1, "locked": True})
    assert rollback == ("SYNC", {"version": 1, "locked": False})
    peer.event("STATE", "bob", 1, state="CLOSED")
    peer.event("STATE", "bob", 1, state="OPEN")
    peer.event("LOCK", "bob", 1, locked=False)
    svc.rust_radial._schedule_relayout()
    svc.rust_radial.sync_locked(False)
    QCoreApplication.processEvents()
    assert svc.cfg.save.call_count == 2 and peer.read() == []


def test_center_flip_finishes_during_item_dismiss_only_for_current_session(service):
    svc, peer = service
    svc.show_menu("bob", {})
    peer.emit(b"READY\n")
    peer.event("STATE", "bob", 1, state="OPEN")
    peer.event("ACT", "bob", 1, action="costume")
    peer.event("ACT", "bob", 1, action="costume")
    peer.event("LOCK", "bob", 1, locked=True)
    peer.event("STATE", "bob", 1, state="CLOSED")
    peer.event("LOCK", "bob", 1, locked=False)
    svc.open_settings.assert_called_once_with("OPEN_SETTINGS\tcostumes\tbob")
    svc.cfg.save.assert_called_once_with(patch={"drag_locked": True})
    svc.broadcast.assert_called_once_with('SETTINGS\t{"drag_locked": true}')


def test_retiring_a_role_keeps_others_open(service):
    svc, peer = service
    svc.show_menu("愛音", {})
    svc.show_menu("bob", {})
    peer.emit(b"READY\n")
    peer.event("STATE", "愛音", 1, state="OPEN")
    peer.event("STATE", "bob", 2, state="OPEN")
    svc.handle_line('PEER_OFFLINE\t{"character":"愛音"}')
    peer.emit(b"ACK\nACK\n")
    peer.event("ACT", "愛音", 1, action="costume")
    svc.open_settings.assert_not_called()
    peer.event("ACT", "bob", 2, action="costume")
    svc.open_settings.assert_called_once_with("OPEN_SETTINGS\tcostumes\tbob")
    assert peer.read()[-1] == ("DROP", dict(version=1, character_id="愛音", request_id=1))
    assert peer.generation == 1 and set(svc.rust_radial.child.sessions) == {"bob"}


def test_plugin_buttons_hooks_and_role_identity(service):
    svc, peer = service
    svc._radial_plugins = svc._radial_bridge = Mock()
    plugins = svc._plugins = Mock()
    plugins.contributions.list.return_value = [
        {"plugin_id": "example", "id": "one", "spec": {"label": "我的按钮", "glyph": "🪄"}},
        {"plugin_id": "example", "id": "two", "spec": {"color": [0, 70, 255], "enabled": False}},
    ]
    plugins.dispatch_event.side_effect = [
        {"cancelled": True},
        {"payload": {"action": "costume", "character": "bob"}},
        {"payload": {"action": "plugin:example:one"}},
    ]
    for req in range(1, 4):
        svc.show_menu("愛音", {})
        if req == 1:
            peer.emit(b"READY\n")
        peer.event("STATE", "愛音", req, state="OPEN")
        peer.event("ACT", "愛音", req, action="plugin:example:two")
        peer.event("ACT", "愛音", req, action="plugin:example:one")
    buttons = peer.read()[-1][1]["items"]
    assert buttons[-2] == dict(action="plugin:example:one", label="我的按钮", glyph="🪄", color=[91, 91, 116], enabled=True)
    assert not buttons[-1]["enabled"] and buttons[-1]["color"] == [0, 70, 255]
    assert plugins.dispatch_event.call_count == 3
    svc.open_settings.assert_called_once_with("OPEN_SETTINGS\tcostumes\t愛音")
    plugins.notify_event.assert_called_once_with("radial.action", {"character": "愛音", "action": "plugin:example:one"})


@pytest.mark.parametrize("safe_mode", [False, True])
def test_native_radial_extension_respects_safe_mode_and_loads_once(service, monkeypatch, tmp_path, safe_mode):
    from plugin_system.supervisor import PluginSupervisor

    svc, peer = service
    # Leave room for macOS's per-user temporary directory and "-plugin-rpc"
    # in the local socket path.
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "r-" + uuid.uuid4().hex[:12])
    monkeypatch.setenv("BANDORI_PET_PLUGIN_HOME", str(tmp_path / "plugins"))
    for key in ("BANDORI_PLUGIN_RPC_NAME", "BANDORI_PLUGIN_COMPONENT_TOKEN"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv(key, "")
    plugins = svc._plugins = PluginSupervisor(safe_mode=safe_mode)
    plugin_id = "com.example.menu"
    manifest = {
        "id": plugin_id, "name": "Menu", "version": "1.0.0", "schema_version": 1,
        "language": "python", "execution": "native", "api": ">=1.0,<2.0", "app": ">=3.1.4,<4.0",
        "entrypoints": {"radial": "menu.py"}, "permissions": {}, "platforms": ["windows", "macos", "linux"],
    }
    (tmp_path / "menu.py").write_text("""
def activate_native(host):
    host.api.ui.register({"location":"radial_menu", "id":"extra", "glyph":"+"})
    def before(data):
        return {"patch": {"action":"costume"}} if data["action"].endswith(":extra") else None
    host.api.events.on("radial.action.before", before)
""", encoding="utf-8")
    plugins.state.set_plugin(plugin_id, {
        "execution": "native", "enabled": True, "active_version": "1.0.0",
        "versions": {"1.0.0": {"manifest": manifest, "path": str(tmp_path)}},
    })
    try:
        svc.show_menu("愛音", {})
        svc.show_menu("bob", {})
        peer.emit(b"READY\n")
        if safe_mode:
            assert not svc._radial_plugins.loaded
            assert all(not item["action"].startswith("plugin:") for _, data in peer.read() for item in data["items"])
            return
        assert len(svc._radial_plugins.loaded) == 1, plugins.state.plugin(plugin_id)
        action = "plugin:com.example.menu:extra"
        assert [cmd[1]["items"][-1]["action"] for cmd in peer.read()] == [action, action]
        peer.event("STATE", "bob", 2, state="OPEN")
        peer.event("ACT", "bob", 2, action=action)
        svc.open_settings.assert_called_once_with("OPEN_SETTINGS\tcostumes\tbob")
    finally:
        svc.close()
        plugins.close()


def wait_until(predicate):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail("Timed out waiting for the shared Rust radial host")


@pytest.mark.skipif(not os.getenv("BANDORI_RUST_RADIAL_EXE"), reason="Desktop test requires BANDORI_RUST_RADIAL_EXE")
def test_shared_desktop_host_reopen_drop_crash_and_restart(application, monkeypatch):
    import psutil

    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *_: None)
    owner = OwnedProcesses()
    svc = NativePetServices(application, {}, Mock(), Mock(), Mock(), owner)
    chars = [f"角色{i}" for i in range(10)]
    svc.configure_models([dict(character=c) for c in chars])
    errors = []
    svc.rust_radial.launch_failed.connect(errors.append)
    try:
        for i in range(50):
            char = chars[i % len(chars)]
            svc.show_menu(char, {"x": 160 + i * 15, "y": 400})
            if i < 40:
                svc.rust_radial.dismiss(char)
        child = svc.rust_radial.child
        wait_until(lambda: child.ready and not child.pending and not child.inflight
                   and all(s.opened and not s.closed for s in child.sessions.values()))
        assert not errors and len(owner._children) == 1 and set(child.sessions) == set(chars)
        proc = psutil.Process(child.process.processId())
        assert Path(proc.exe()).resolve() == Path(os.environ["BANDORI_RUST_RADIAL_EXE"]).resolve()
        assert not proc.children()
        if sys.platform == "win32":
            modules = [Path(area.path).name.lower() for area in proc.memory_maps()]
            assert not any(name.startswith(("qt6", "python", "pyside6")) for name in modules)
        assert not child.deadline.isActive()
        svc.handle_line("PEER_OFFLINE\t" + json.dumps({"character": chars[0]}))
        wait_until(lambda: not child.inflight)
        assert chars[0] not in child.sessions
        old_path = queue_file_path(child.commands.key)
        child.process.kill()
        wait_until(lambda: svc.rust_radial.child is None)
        assert not old_path.exists()
        svc.show_menu(chars[1], {"x": 500, "y": 400})
        new = svc.rust_radial.child
        wait_until(lambda: new.sessions[chars[1]].opened)
        assert new is not child and not errors
    finally:
        svc.close()
        wait_until(lambda: not owner._children)
        svc.deleteLater()


def _crash_parent():
    """Exit with an open desktop menu and a live mapping, bypassing Qt cleanup."""
    app = QCoreApplication([])
    owner = OwnedProcesses()
    svc = NativePetServices(app, {}, Mock(), Mock(), Mock(), owner)
    svc.configure_models([dict(character="orphan-test")])
    svc.show_menu("orphan-test", {"x": 500, "y": 400})
    child = svc.rust_radial.child
    wait_until(lambda: child.sessions["orphan-test"].opened)
    print(json.dumps([child.process.processId(), str(queue_file_path(child.commands.key))]), flush=True)
    os._exit(42)


@pytest.mark.skipif(not os.getenv("BANDORI_RUST_RADIAL_EXE"), reason="Desktop test requires BANDORI_RUST_RADIAL_EXE")
@pytest.mark.parametrize("_trial", range(10) if sys.platform == "linux" else range(1))
def test_abrupt_parent_exit_releases_process_and_mapping(application, _trial):
    import psutil

    result = subprocess.run(
        [sys.executable, "-c", "from tests.test_native_radial import _crash_parent; _crash_parent()"],
        capture_output=True, text=True, timeout=20,
        env={**os.environ, "BANDORI_PLUGIN_RPC_NAME": "", "BANDORI_PLUGIN_COMPONENT_TOKEN": ""},
    )
    assert result.returncode == 42, (result.stdout, result.stderr)
    pid, path = json.loads(result.stdout)
    try:
        wait_until(lambda: not psutil.pid_exists(pid) and not Path(path).exists())
    except pytest.fail.Exception:
        try:
            proc = psutil.Process(pid)
            status = proc.status()
            parent_pid = proc.ppid()
        except psutil.NoSuchProcess:
            status = "gone"
            parent_pid = None
        pytest.fail(
            f"Radial cleanup did not finish: pid={pid}, status={status}, "
            f"ppid={parent_pid}, mapping_exists={Path(path).exists()}"
        )


@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("BANDORI_RUST_RADIAL_EXE"),
                    reason="Exercises the Win32 layered window adapter")
def test_windows_popup_reuse_placement_and_clicks(application):
    """Exercise only the test process's windows. Never move the user's pointer."""
    import ctypes as ct
    from ctypes import wintypes as win
    import queue
    import threading

    user = ct.WinDLL("user32")
    user.FindWindowExW.restype = win.HWND
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE
    previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
    lines = queue.Queue()
    process = subprocess.Popen([os.environ["BANDORI_RUST_RADIAL_EXE"], "--stdio"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def reader():
        for line in process.stdout:
            lines.put(line.decode().strip())

    def expect(kind):
        line = lines.get(timeout=10)
        command, _, raw = line.partition("\t")
        assert command == kind, line
        return json.loads(raw) if raw else None

    def owned_window():
        hwnd = win.HWND()
        pid = win.DWORD()
        while True:
            hwnd = win.HWND(user.FindWindowExW(None, hwnd, "BandoriPet.Radial", None))
            if not hwnd:
                return None
            user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            if pid.value == process.pid and user.IsWindowVisible(hwnd):
                return hwnd

    def geometry():
        hwnd = owned_window()
        if hwnd:
            r = win.RECT()
            assert user.GetWindowRect(hwnd, ct.byref(r))
            return (r.left, r.top, r.right - r.left, r.bottom - r.top)

    def click(hwnd, x, y):
        for msg in (0x200, 0x201, 0x202):  # move, press, release
            assert user.PostMessageW(hwnd, msg, 0, x | (y << 16))

    try:
        threading.Thread(target=reader, daemon=True).start()
        expect("READY")
        first = None
        for request, (x, y) in enumerate([(0, 0), (799, 0), (0, 599), (799, 599)], 1):
            screen = dict(name="test", geometry=[0, 0, 800, 600], available=[0, 0, 800, 600], scale=1.5)
            session = dict(character_id="香澄", request_id=request, version=1)
            items = [dict(action=action, label=action, color=[80, 100, 120])
                     for action in ("chat", "costume", "motion", "pixel")]
            chat = dict(pet=[0, 0, 400, 500], group_characters=["香澄"], hook=True)
            payload = dict(session, x=x, y=y, items=items, screens=[screen], chat=chat)
            process.stdin.write(("SHOW\t" + json.dumps(payload) + "\n").encode())
            process.stdin.flush()
            assert expect("STATE") == dict(session, state="OPEN")
            expect("ACK")
            target = (690 if x else -60, 390 if y else -60, 570, 570)
            wait_until(lambda: geometry() == target)
            hwnd = owned_window()
            first = first or hwnd
            assert first.value == hwnd.value
            flags = user.GetWindowLongW(hwnd, -20)
            assert flags & 0x80000 and flags & 0x80 and flags & 0x8000000 and flags & 8
        time.sleep(.25)
        click(hwnd, 285, 285)
        assert expect("LOCK") == dict(session, locked=True)
        click(hwnd, 285, 120)
        click(hwnd, 285, 120)
        assert expect("ACT") == dict(session, action="chat")
        assert expect("STATE") == dict(session, state="CLOSED")
        wait_until(lambda: not owned_window())
        # A slow plugin can still approve this click. An old request and a
        # duplicate approval must never reach the launcher. No config is set
        # in this standalone host, so a valid launch emits exactly one error.
        for request in (3, 4, 4):
            approval = dict(session, request_id=request, chat=chat)
            process.stdin.write(("CHAT\t" + json.dumps(approval) + "\n").encode())
        process.stdin.flush()
        replies = [lines.get(timeout=5) for _ in range(4)]
        assert replies.count("ACK") == 3
        assert sum(line.startswith("CHAT_ERROR\t") and "Missing Rust chat" in line for line in replies) == 1
    finally:
        user.SetThreadDpiAwarenessContext(win.HANDLE(previous))
        process.stdin.close()
        process.wait(timeout=10)
    assert process.returncode == 0
    assert lines.empty()


@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("BANDORI_RUST_RADIAL_EXE")
                    or not os.getenv("BANDORI_CHAT_TEST_EXE"), reason="Requires both Windows native binaries")
@pytest.mark.parametrize("headless", [False, True], ids=["cold", "existing"])
def test_direct_chat_without_controller_dispatch(application, monkeypatch, tmp_path, headless):
    """Stop pumping Qt during the click. No action handler or Python bus is available."""
    import ctypes as ct
    from ctypes import wintypes as win
    from contextlib import ExitStack

    import psutil

    from bandori_chat import chat_runtime
    from bandori_core import mapped_memory, native_chat
    from bandori_core._pet_ipc import NativeQueue

    binary = Path(os.environ["BANDORI_CHAT_TEST_EXE"]).resolve(strict=True)
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(binary))
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("BANDORI_PLUGIN_RPC_NAME", raising=False)
    monkeypatch.delenv("BANDORI_PLUGIN_COMPONENT_TOKEN", raising=False)
    monkeypatch.setattr(chat_runtime, "chat_lock_path", lambda: tmp_path / "chat.lock")
    monkeypatch.setattr(native_chat, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(native_chat, "app_base_dir", lambda: tmp_path)
    monkeypatch.setattr(mapped_memory, "queue_file_path", lambda key: tmp_path / key)
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *_: None)
    monkeypatch.setattr(radial, "desktop_snapshot", lambda: {"screens": [
        dict(name="test", geometry=[0, 0, 800, 600], available=[0, 0, 800, 600], scale=1.0),
    ]})
    user = ct.WinDLL("user32")
    user.FindWindowExW.restype = win.HWND
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE
    owner = OwnedProcesses()
    cfg = dict(user_name="guest", companion_enabled=False, character="a")
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    svc = NativePetServices(application, cfg, Mock(), Mock(), Mock(), owner)
    svc.configure_models([dict(character="a"), dict(character="bob")])
    svc.roles["bob"]["position"] = dict(x=-1900, y=10, w=420, h=500)
    svc.open_chat = Mock()
    svc.menu_action = Mock()
    runtime = svc.rust_chat
    errors = []
    runtime.launch_failed.connect(errors.append)
    svc.rust_radial.launch_failed.connect(errors.append)

    def click(char):
        svc.show_menu(char, {"x": 400, "y": 300})
        menu = svc.rust_radial.child
        wait_until(lambda: menu.sessions[char].opened and not menu.inflight)
        time.sleep(.25)
        hwnd = win.HWND()
        pid = win.DWORD()
        while True:
            hwnd = win.HWND(user.FindWindowExW(None, hwnd, "BandoriPet.Radial", None))
            assert hwnd, "No visible menu for test process"
            user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            if pid.value == menu.process.processId() and user.IsWindowVisible(hwnd):
                break
        for msg in (0x200, 0x201, 0x202):
            assert user.PostMessageW(hwnd, msg, 0, 190 | (80 << 16))
        return psutil.Process(pid.value)

    def expect_role(char):
        wait_until(lambda: runtime.chat and runtime.chat.gateway)
        gateway = runtime.chat.gateway
        wait_until(lambda: gateway._plugin_call("chat.info", {})["character"] == char)
        assert not errors
        svc.menu_action.assert_not_called()
        svc.open_chat.assert_not_called()
        svc.broadcast.assert_not_called()
        return gateway

    with ExitStack() as stack:
        # PostMessage scales pointer coordinates between awareness modes.
        previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
        stack.callback(user.SetThreadDpiAwarenessContext, win.HANDLE(previous))
        _, args = native_chat.program_and_args([])
        for key in ("--inbound", "--reliable-inbound", "--broadcast", "--control"):
            queue = NativeQueue.create(Path(args[args.index(key) + 1]), 64, 4096)
            stack.callback(queue.close)
        chat = None
        try:
            if headless:
                runtime.open_chat(["--character", "a", "--headless"])
                expect_role("a")
                chat = psutil.Process(runtime.chat.process.processId())
            menu = click("bob")
            if not headless:
                # Deliberately avoid processEvents: the menu itself must spawn Chat.
                until = time.monotonic() + 8
                while not menu.children() and time.monotonic() < until:
                    time.sleep(.01)
                if not menu.children():
                    QCoreApplication.processEvents()
                    pytest.fail(f"No Chat child: {errors}, {svc.menu_action.call_args}, {svc.rust_radial.child.sessions}")
                chat, = menu.children()
                assert Path(chat.exe()).resolve() == binary
                flags = chat.cmdline()
                assert flags[flags.index("--character") + 1] == "bob" and "--start-private-chat" in flags
                assert flags[flags.index("--pet-x") + 1] == "-1900"
                assert json.loads(flags[flags.index("--group-characters") + 1]) == ["a", "bob"]
            gateway = expect_role("bob")
            assert click("a") == menu
            assert expect_role("a") is gateway
            assert chat.is_running() and menu.children() == ([] if headless else [chat])
            assert len(owner._children) == (2 if headless else 1)
            if not headless:
                svc.rust_radial.child.process.kill()
                wait_until(lambda: not chat.is_running() and runtime.chat is None)
        finally:
            svc.close()
            wait_until(lambda: not owner._children and (not chat or not chat.is_running()))
            svc.deleteLater()
