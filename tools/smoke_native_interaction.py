"""Exercise an isolated renderer through its real IPC and (Windows) HWND.

Example: python tools/smoke_native_interaction.py --model models/arisa.zst::live_default/model.json
Use --pixel for sprite mode and --software for the CPU adapter. Requires Pillow,
psutil and the project's IPC bindings. The probe never moves the system cursor.
"""
import argparse
from contextlib import ExitStack, closing, contextmanager
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import psutil

from _renderer_probe import model_spec, opaque_point

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bandori_core.mapped_memory import queue_file_path  # noqa: E402
from bandori_core.native_pet import native_program_and_args  # noqa: E402
from bandori_core.shared_memory_ipc import (  # noqa: E402
    SharedMemoryLineQueue, decode_ipc_envelope, encode_ipc_envelope,
)


class Probe:
    def __init__(self, child, lanes, character, start):
        self.child = child
        self.lanes = lanes
        self.character = character
        self.instance = f"native-pet-{child.pid}"
        self.start = start
        self.milestones = {}
        self.events = []
        self.positions = []
        self.desktop_scale = 1.0
        self.reliable = []

    def send(self, command, data=None, reliable=True):
        line = command if data is None else command + "\t" + json.dumps(data)
        frame = encode_ipc_envelope("interaction-probe", line, reliable=reliable)
        if not self.lanes[3 if reliable else 2].publish(frame):
            raise RuntimeError("IPC publish failed")

    def control(self, command, **fields):
        self.send("NATIVE_CONTROL", dict(character=self.character, instance=self.instance,
                                         command=command, **fields))

    def poll(self):
        for index, lane in enumerate(self.lanes[:2]):
            for raw in lane.read_available():
                frame = decode_ipc_envelope(raw)
                assert frame.sender_id == self.instance
                assert bool(frame.reliable) == bool(index)
                cmd, _, body = frame.line.partition("\t")
                elapsed = round((time.perf_counter() - self.start) * 1000, 3)
                if index:
                    self.reliable.append(cmd)
                if cmd == "NATIVE_EVENT":
                    item = json.loads(body)
                    assert item["instance"] == self.instance
                    kind, data = item["event"], item["data"]
                    if kind == "error":
                        raise RuntimeError(data)
                    self.events.append((kind, data))
                    if kind == "ready":
                        self.milestones.setdefault("ready_ms", elapsed)
                    if kind == "presentation" and data["visible"]:
                        self.milestones.setdefault("first_visible_ms", elapsed)
                elif cmd == "PEER_POS":
                    p = json.loads(body)
                    assert p["instance"] == self.instance and p["w"] > 0 and p["h"] > 0
                    key = "scale" if sys.platform == "darwin" else "wayland_scale"
                    self.desktop_scale = p.get(key, 1.0)
                    self.milestones.setdefault("first_position_ms", elapsed)
                    self.positions.append((index, (p["x"], p["y"], p["w"], p["h"])))
        if self.child.poll() is not None:
            raise RuntimeError(self.child.communicate()[1].decode(errors="replace"))

    def wait(self, predicate, label, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll()
            if result := predicate():
                return result
            time.sleep(0.002)
        seen = [e for e, _ in self.events[-10:]]
        raise TimeoutError(f"{label}, received {seen}, last positions {self.positions[-3:]}")

    def receive(self, name, **fields):
        def find():
            for i, (kind, data) in enumerate(self.events):
                if kind == name and all(data.get(k) == v for k, v in fields.items()):
                    return self.events.pop(i)

        return self.wait(find, name)[1]

    def status(self):
        self.control("status")
        return self.receive("status")

    def position(self, x, y):
        self.wait(lambda: self.positions and self.positions[-1][1][:2] == (x, y), f"move to {x},{y}")

    def start_frame(self, pixel):
        self.wait(lambda: len(self.milestones) == 3, "first visible GPU frame", timeout=15)
        self.receive("ready", pet_mode="pixel" if pixel else "live2d")
        self.receive("presentation", visible=True, pressed=False)
        self.events.clear()
        return self.positions[0][1]

    def shutdown(self):
        self.send("SHUTDOWN")
        _, stderr = self.child.communicate(timeout=5)
        assert self.child.returncode == 0, stderr.decode(errors="replace")
        lines = [decode_ipc_envelope(raw).line for raw in self.lanes[1].read_available()]
        assert lines.count(f"UNREGISTER\tPET\t{self.character}") == 1
        assert all(lane.dropped_messages == 0 for lane in self.lanes[:2])
        assert b"ring lost" not in stderr and b"publish failed" not in stderr


@contextmanager
def renderer(spec, character, pixel, software, *, session=None, binary=None):
    with ExitStack() as stack:
        if session is None:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="renderer-")))
        elif isinstance(session, tempfile.TemporaryDirectory):
            directory = Path(session.name)
        else:
            raise TypeError("A private renderer session must be a TemporaryDirectory")
        config = directory / "config.json"
        model = dict(character=character, costume="probe", path=spec, pet_mode="pixel" if pixel else "live2d",
                     pixel_window_x=90, pixel_window_y=110, window_x=100, window_y=100)
        settings = dict(models=[model], fps=60, live2d_scale=50, move_all_roles_together=True,
                        drag_locked=True, gpu_acceleration=not software, music_bounce_enabled=False)
        config.write_text(json.dumps(settings), encoding="utf-8")
        args = native_program_and_args(ROOT, character, "probe", spec, config_path=config, data_dir=directory)
        program, flags = args
        assert "--restart-command" not in flags
        lanes = []
        for flag in ("--inbound", "--reliable-inbound", "--broadcast", "--control"):
            queue = SharedMemoryLineQueue.create("interaction-" + uuid.uuid4().hex, slot_count=64)
            lanes.append(stack.enter_context(closing(queue)))
            flags[flags.index(flag) + 1] = str(queue_file_path(queue.key))
        start = time.perf_counter()
        child = stack.enter_context(subprocess.Popen(
            [binary or program, *flags, "--exit-after", "45"], cwd=directory,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))
        stack.callback(child.kill)
        yield Probe(child, lanes, character, start), directory


def windows_clicks(probe, point):
    """Post local mouse messages only to a verified window of the owned PID."""
    import ctypes as ct
    from ctypes import wintypes as win

    user = ct.WinDLL("user32", use_last_error=True)
    user.FindWindowExW.restype = win.HWND
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE
    previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
    pid = win.DWORD()

    def owned(hwnd):
        user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        return probe.child.poll() is None and pid.value == probe.child.pid and user.IsWindowVisible(hwnd)

    def locate():
        hwnd = win.HWND()
        while True:
            hwnd = win.HWND(user.FindWindowExW(None, hwnd, None, None))
            if not hwnd or owned(hwnd):
                return hwnd

    try:
        hwnd = probe.wait(locate, "visible HWND")
        x, y = point
        # Distinct positions prevent winit coalescing the motion following
        # an implicit capture change while the real cursor remains elsewhere.
        def post(offset, down, buttons):
            assert owned(hwnd)
            for msg, state, dy in ((0x200, 0, -1), (down, buttons, -1),
                                   (0x200, buttons, 0), (down + 1, 0, 0)):
                assert user.PostMessageW(hwnd, msg, state, (x + offset) | ((y + dy) << 16))
        post(-1, 0x204, 2)
        menu = probe.receive("context_menu")
        assert all(math.isfinite(menu[k]) for k in ("x", "y"))
        anchor = win.POINT(x - 1, y)
        assert user.ClientToScreen(hwnd, ct.byref(anchor))
        assert menu["coordinate_space"] == "native_physical"
        assert (menu["x"], menu["y"]) == (anchor.x, anchor.y), "menu is not at the hit-tested click"
        time.sleep(0.08)
        post(0, 0x201, 1)
        probe.receive("presentation", visible=True, pressed=True)
        clicked = probe.receive("clicked")
        assert clicked["region"] and (clicked["x"], clicked["y"]) == (x, y)
        time.sleep(0.08)
        post(1, 0x201, 1)
        probe.receive("double_click")
        probe.receive("presentation", visible=True, pressed=False)
        return clicked["region"]
    finally:
        if previous:
            user.SetThreadDpiAwarenessContext(win.HANDLE(previous))


def exercise(probe, directory, pixel):
    x, y, width, height = probe.start_frame(pixel)
    assert probe.positions[0][0] == 1
    assert probe.reliable.index("REGISTER") < probe.reliable.index("PEER_POS")
    process = psutil.Process(probe.child.pid)
    modules = [Path(item.path).name.lower() for item in process.memory_maps()]
    assert not any(s.startswith(("qt5", "qt6", "pyside", "python", "libpython", "libqt", "luajit"))
                   for s in modules)
    assert not process.children()
    result = dict(probe.milestones, modules=len(modules), rss=process.memory_info().rss,
                  threads=process.num_threads(), size=[width, height])
    snapshot = directory / "frame.png"
    probe.control("snapshot", path=str(snapshot))
    probe.receive("snapshot", path=str(snapshot))
    point = opaque_point(snapshot, width, height)
    if sys.platform == "win32":
        result["click_region"] = windows_clicks(probe, point)
    probe.send(f"LIP\t{probe.character}\t0.75\t-0.25", reliable=False)
    probe.wait(lambda: probe.status()["mouth"] == [0.75, -0.25], "mouth opened")
    time.sleep(0.8)
    assert probe.status()["mouth"] == [0, 0]
    probe.control("position", x=x + 8, y=y + 8)
    probe.position(x + 8, y + 8)
    peer = dict(character="other", instance="peer", drag_id="1")
    probe.send("PEER_DRAG", dict(peer, total_dx=12, total_dy=6), reliable=False)
    probe.position(x + 20, y + 14)
    final = dict(peer, total_dx=24, total_dy=16)
    probe.send("PEER_DRAG_END", final)
    probe.position(x + 32, y + 24)
    probe.send("PEER_DRAG", dict(peer, total_dx=5, total_dy=1), reliable=False)
    probe.send("PEER_DRAG_END", final)
    after = len(probe.positions)
    probe.wait(lambda: len(probe.positions) > after, "post-drag position")
    assert all(p[:2] == (x + 32, y + 24) for _, p in probe.positions[after:])
    second = dict(peer, drag_id="2", total_dx=12, total_dy=8, desktop_scale=2 * probe.desktop_scale)
    probe.send("PEER_DRAG", second, reliable=False)
    probe.position(x + 38, y + 28)
    probe.send("PEER_DRAG_END", final)  # late duplicate from the first drag
    probe.send("PEER_DRAG", dict(peer, total_dx=2, total_dy=4), reliable=False)
    probe.send("PEER_DRAG_END", dict(second, total_dx=16, total_dy=12))
    probe.position(x + 40, y + 30)
    after = len(probe.positions)
    probe.wait(lambda: len(probe.positions) > after, "delayed drag packets drained")
    assert all(p[:2] == (x + 40, y + 30) for _, p in probe.positions[after:])
    assert any(index == 0 for index, _ in probe.positions)
    probe.events.clear()
    probe.control("visibility", visible=False)
    probe.receive("presentation", visible=False)
    probe.control("visibility", visible=True)
    probe.receive("presentation", visible=True)
    probe.shutdown()
    return result


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--character", default="arisa")
    parser.add_argument("--pixel", action="store_true")
    parser.add_argument("--software", action="store_true")
    parser.add_argument("--binary", type=Path)
    args = parser.parse_args()
    if args.binary:
        os.environ["BANDORI_PET_NATIVE"] = str(args.binary.resolve(strict=True))
    spec = model_spec(ROOT, args.model)
    with renderer(spec, args.character, args.pixel, args.software) as (probe, directory):
        result = exercise(probe, directory, args.pixel)
        print(json.dumps(dict(result, pixel=args.pixel, software=args.software)))


if __name__ == "__main__":
    main()
