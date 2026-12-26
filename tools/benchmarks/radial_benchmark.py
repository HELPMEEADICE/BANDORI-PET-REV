"""Windows desktop benchmark. Requires Python dependencies in both worktrees.

Measure real menus via the shipping queue implementations. Detect the first
nontransparent pixel by the owner PID at the menu center, without grabbing the
user's desktop or moving the cursor. Keep the benchmark area unobstructed.
"""
import argparse
import ctypes
import ctypes.wintypes
import json
import os
from pathlib import Path
from queue import Empty, Queue
from statistics import median
import subprocess
import sys
from threading import Thread
from time import perf_counter as clock, sleep
import uuid

import psutil
from PySide6.QtWidgets import QApplication
from radial_visual import items, ROOT

sys.path.insert(0, str(ROOT))
from bandori_core import native_chat
from bandori_core.ipc_bus import radial_command_queue_key, RADIAL_SLOT_SIZE
from bandori_core.mapped_memory import queue_file_path
from bandori_core.native_radial import desktop_snapshot
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, make_shared_memory_key


def until(predicate, limit=12):
    deadline = clock() + limit
    while clock() < deadline:
        if predicate():
            return clock()
        sleep(0.001)
    raise TimeoutError("Menu did not reach the expected state")


class Peer:
    def __init__(self, legacy, exe):
        self.legacy = legacy
        key = uuid.uuid4().hex
        self.cmd = SharedMemoryLineQueue.create(
            radial_command_queue_key(key), slot_count=8, slot_size=8192 if legacy else RADIAL_SLOT_SIZE)
        self.events = None
        self.lines = Queue()
        if legacy:
            self.events = SharedMemoryLineQueue.create(
                make_shared_memory_key(key, "radial-event"), slot_count=8, slot_size=4096)
            args = [sys.executable, str(legacy / "radial_menu_process.py"), "--channel-name", key]
        else:
            args = [exe, "--parent-pid", str(os.getpid()), "--commands", queue_file_path(self.cmd.key)]
        self.start = clock()
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     cwd=legacy or ROOT, bufsize=0)
        self.stats = psutil.Process(self.proc.pid)
        if not legacy:
            Thread(target=self._reader, daemon=True).start()
        self.ready = until(lambda: self.expect("READY"))
        if not legacy:
            try:
                program, arguments = native_chat.program_and_args([])
                config = {"program": program, "args": arguments}
            except (OSError, RuntimeError) as exc:
                config = {"error": str(exc)}
            self.proc.stdin.write(b"CHAT_CONFIG\t" + json.dumps(config).encode("ascii") + b"\n")

    def _reader(self):
        for line in self.proc.stdout:
            self.lines.put(line.decode().strip())

    def expect(self, state):
        if self.proc.poll() is not None:
            raise RuntimeError(f"Host exited with {self.proc.returncode}")
        if self.events:
            return any(s == state or s == "STATE\t" + state for s in self.events.read_available())
        while True:
            try:
                line = self.lines.get_nowait()
            except Empty:
                return False
            if line == state or (line.startswith("STATE\t") and json.loads(line[6:])["state"] == state):
                return True

    def send(self, cmd, data):
        if data and (cmd == "SHOW" or not self.legacy):
            cmd += "\t" + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        assert self.cmd.publish(cmd)
        if not self.legacy:
            self.proc.stdin.write(b"WAKE\n")

    def shutdown(self):
        try:
            if self.proc.poll() is None:
                self.send("EXIT", None)
                self.proc.wait(timeout=4)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.cmd.close()
            if self.events:
                self.events.close()


def cpu(peers):
    return sum(t.user + t.system for t in (p.stats.cpu_times() for p in peers))


def memory(peers):
    info = [p.stats.memory_info() for p in peers]
    return {key: round(sum(getattr(m, key) for m in info) / 2**20, 2) for key in ("rss", "private")}


def gpu(pid):
    """No WDDM counter instance is different from a measurement of zero."""
    query = (
        "Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory "
        f"-Filter \"Name LIKE 'pid_{pid}_%'\" | Where-Object Name -like 'pid_{pid}_*' "
        "| Select-Object Name,DedicatedUsage,SharedUsage | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", query],
                                timeout=10, capture_output=True, check=True)
        return json.loads(result.stdout) if result.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def bench(legacy, exe, cycles, idle):
    snapshot = desktop_snapshot()
    screen = snapshot["screens"][0]
    _, _, w, h = screen["available"]
    x, y = w // 3, h // 2
    scale = screen["scale"]
    user = ctypes.windll.user32
    user.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
    user.WindowFromPoint.restype = ctypes.wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
    point = ctypes.wintypes.POINT(round(x * scale), round(y * scale))
    pid = ctypes.wintypes.DWORD()

    def visible():
        user.GetWindowThreadProcessId(user.WindowFromPoint(point), ctypes.byref(pid))
        return pid.value == peer.proc.pid

    request = 0
    peers = []
    result = {}
    reopen = []
    content = items()

    def show(char):
        nonlocal request
        request += 1
        payload = dict(x=x, y=y, items=content, locked=False)
        if not legacy:
            payload.update(**snapshot, character_id=str(char), version=1, request_id=request)
            payload["chat"] = dict(pet=[x, y, 400, 500], group_characters=list(map(str, range(10))), hook=False)
        peer.send("SHOW", payload)
        visible_time = until(visible)
        until(lambda: peer.expect("OPEN"))
        return visible_time

    def close(char):
        peer.send("CLOSE", dict(version=1, character_id=str(char), request_id=request))
        until(lambda: peer.expect("CLOSED"))
        until(lambda: not visible())

    def idle_percent():
        start = cpu(peers)
        t = clock()
        sleep(idle)
        return round(100 * (cpu(peers) - start) / (clock() - t), 3)

    try:
        for i in range(10):
            start = clock()
            if not peers or legacy:
                peer = Peer(legacy, exe)
                peers.append(peer)
            first = show(i)
            sleep(.235)
            if i == 0:
                result.update(ready_ms=round(1000 * (peer.ready - peer.start), 2),
                              visible_ms=round(1000 * (first - start), 2), visible_cpu=idle_percent())
                result["gpu"] = gpu(peer.proc.pid)
            close(i)
            if i == 0:
                result["hidden_cpu"] = idle_percent()
                result["before"] = memory(peers)
                t = clock()
                active = cpu(peers)
                for _ in range(cycles):
                    t0 = clock()
                    reopen.append(1000 * (show(i) - t0))
                    sleep(.205)
                    close(i)
                result["cycle_cpu"] = round(100 * (cpu(peers) - active) / (clock() - t), 2)
                result["reopen_ms"] = round(median(reopen), 2)
            if i + 1 in (1, 5, 10):
                result[str(i + 1)] = dict(count=len(peers), **memory(peers))
            print(i + 1, result, flush=True)
        return result
    finally:
        for p in peers:
            p.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--exe", type=Path, default=ROOT / "native/chat/target/release/bandori-radial.exe")
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--idle", type=float, default=5)
    parser.add_argument("--out", type=Path, default=ROOT / ".cache/radial-perf.json")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This benchmark uses Win32 layered window hit testing.")
    app = QApplication([])
    result = dict(dpr=app.primaryScreen().devicePixelRatio(), cycles=args.cycles, idle_s=args.idle)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    for name, old in (("qt", args.legacy.resolve()), ("native", None)):
        result[name] = bench(old, args.exe.resolve(), args.cycles, args.idle)
        args.out.write_text(json.dumps(result, indent=2), "utf-8")


if __name__ == "__main__":
    main()
