"""Exercise a real Rust host in a disposable installation, without user data."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time

import psutil

from smoke_native_environment import LIVE, PIXEL, ROOT, stage


def prepare(folder, extensions, project=ROOT):
    env = stage(folder, project)
    if extensions:
        for file in extensions.glob("_pet_*"):
            if file.suffix in (".pyd", ".so"):
                shutil.copy2(file, folder / "bandori_core")
    env["BANDORI_PYTHON"] = sys.executable
    return env


def resources(proc):
    with proc.oneshot():
        return dict(pid=proc.pid, exe=proc.name(), rss=proc.memory_info().rss,
                    private=proc.memory_full_info().uss, cpu=sum(proc.cpu_times()[:2]),
                    threads=proc.num_threads(), handles=proc.num_handles() if os.name == "nt" else proc.num_fds())


class Host:
    def __init__(self, binary, folder, env, *, safe_mode=False, installed_root=None):
        self.counter = 0
        self.children = {}
        self.responses = queue.Queue(256)
        self.events = []
        self.start = time.perf_counter()
        env = dict(env)
        env.pop("BANDORI_PLUGIN_SAFE_MODE", None)
        flags = ["--safe-mode"] if safe_mode else []
        self.proc = subprocess.Popen([binary, "--stdio", *flags, "--root", installed_root or folder,
                                      "--data-dir", folder], cwd=folder,
                                     env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, encoding="utf-8")
        self.owner = psutil.Process(self.proc.pid)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            self.responses.put(json.loads(line))
        self.responses.put(None)

    def call(self, method, **params):
        self.counter += 1
        try:
            self.proc.stdin.write(json.dumps(dict(version=1, id=self.counter, method=method, params=params)) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            try:
                code = self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = "still running"
            raise RuntimeError(f"host pipe failed during {method}, exit code {code}") from exc
        while True:
            msg = self.responses.get(timeout=10)
            if msg is None:
                raise RuntimeError(f"host exited during {method} with {self.proc.poll()}")
            if "event" in msg:
                self.events.append(msg)
                continue
            assert msg["id"] == self.counter and "result" in msg, (method, msg.get("error"))
            return msg["result"]

    def wait(self, label, check, interval=0.04):
        deadline = time.monotonic() + 30
        while True:
            state = self.call("runtime.status")
            for c in state["children"]:
                if c["pid"] not in self.children:
                    try:
                        self.children[c["pid"]] = psutil.Process(c["pid"])
                    except psutil.NoSuchProcess:
                        pass
            if check(state):
                print("OK", label, round((time.perf_counter() - self.start) * 1000, 2), flush=True)
                return state
            if time.monotonic() > deadline:
                raise TimeoutError((label, state, self.call("diagnostics.ipc")))
            time.sleep(interval)

    def native(self):
        processes = [self.owner, *self.owner.children(recursive=True)]
        for proc in processes:
            assert not proc.name().lower().startswith("python")
            for item in proc.memory_maps():
                name = os.path.basename(item.path).lower()
                if name.startswith(("python", "pyside", "qt5", "qt6", "libpython", "libqt")):
                    raise AssertionError((proc.name(), name))
        print("native", json.dumps([resources(proc) for proc in processes]), flush=True)

    def close(self):
        if self.proc.poll() is None:
            self.call("runtime.shutdown")
        code = self.proc.wait(timeout=12)
        assert code == 0, f"host exited with code {code} (0x{code & 0xffffffff:08x})"
        assert not any(p.is_running() for p in self.children.values())
        print("OK all children reaped", len(self.children), flush=True)


def ready(state, *models):
    return len(state["pets"]) == len(models) and all(
        any(pet["character"] == m["character"] and pet["mode"] == m["pet_mode"] and pet["position"]
            for pet in state["pets"]) for m in models)


def active(state, kind):
    return any(c["kind"] == kind and c["ready"] and not c["retired"] for c in state["children"])


def steady(host, seconds):
    start = time.monotonic()
    expected = host.owner.children()
    ids = sorted(p.pid for p in expected)
    assert len(ids) == 2, ids
    host.call('runtime.subscribe', topics=['process.exited', 'configuration.changed'])
    host.events.clear()
    initial = host.call("diagnostics.ipc")
    while time.monotonic() - start < seconds:
        time.sleep(min(10, max(0, seconds - (time.monotonic() - start))))
        state = host.call("runtime.status")
        assert ready(state, PIXEL, LIVE)
        pets = host.owner.children()
        current = sorted(p.pid for p in pets)
        owned = sorted(c["pid"] for c in state["children"])
        if owned != ids or current != ids or any(not p.is_running() for p in expected) or host.events:
            print("unexpected process transition", json.dumps(dict(
                elapsed=time.monotonic() - start, expected=ids, observed=current, supervised=owned,
                running=[p.is_running() for p in expected], events=host.events,
                children=[resources(p) for p in pets], stats=host.call("diagnostics.ipc"))), flush=True)
            raise AssertionError("stable process set or subscription changed")
        stats = host.call("diagnostics.ipc")
        assert all(stats[k] == initial[k] for k in ("dropped_transient", "dropped_reliable", "event_overflow",
                                                      "read_errors", "publish_errors"))
        print("monitor", round(time.monotonic() - start, 2), json.dumps(
            dict(processes=[resources(p) for p in [host.owner, *pets]], stats=stats)), flush=True)


def input_probe(host, state, extensions):
    """Drive the existing high-frequency protocol from the test runner only."""
    live = next(p for p in state["pets"] if p["character"] == "anon")
    pid = int(live["instance"].rsplit("-", 1)[1])
    args = host.children[pid].cmdline()
    paths = [Path(args[args.index(key) + 1]) for key in ("--inbound", "--reliable-inbound")]
    ext = next(p for p in extensions.glob("_pet_ipc.*") if p.suffix in (".so", ".pyd"))
    spec = importlib.util.spec_from_file_location("_pet_ipc", ext)
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    sender = lib.NativeSender(paths, "oneshot-smoke")
    pos = live["position"]
    host.call("pet.control", character="anon", command="position",
              data={"x": pos["x"] + (80 if pos["x"] < 160 else -80), "y": pos["y"]})
    host.wait("new position snapshot", lambda s: any(
        pet["instance"] == live["instance"] and pet["position"]["x"] != pos["x"] for pet in s["pets"]))
    host.call("runtime.subscribe", topics=["pet.event"])
    host.events.clear()
    assert sender.send(["ACTION\tanon\twink01", 'EMOTION\t{"character":"anon","expression_tags":["smile"]}',
                        "PREVIEW_MOTION\tanon\tbye01\tsmile01", "LIP\tanon\t0.5\t0.25"])
    statuses = {}
    deadline = time.monotonic() + 3
    while len(statuses) < 2 or statuses.get("anon", {}).get("mouth") != [0.5, 0.25]:
        for character in ("anon", "arisa"):
            host.call("pet.control", character=character, command="status")
        time.sleep(0.04)
        host.call("runtime.status")
        for event in host.events:
            msg = event["data"]
            if event["event"] == "pet.event" and msg["event"] == "status":
                statuses[msg["character"]] = msg["data"]
        host.events.clear()
        if time.monotonic() > deadline:
            raise TimeoutError(("targeted lip", {k: v.get("mouth") for k, v in statuses.items()}))
    assert statuses["arisa"]["mouth"] == [0, 0]
    assert all(s["fps"] == 47 for s in statuses.values())
    assert sender.send(["LIP\tanon\t0\t0"])
    host.call("runtime.subscribe", topics=[])
    print("OK targeted lip and settings", flush=True)
    return sender


def exercise(host, args):
    start = host.wait("pixel_ready_ms", lambda s: ready(s, PIXEL), 0.01)
    host.native()
    if args.startup_only:
        return
    host.call("config.patch", changes=dict(models=[PIXEL, LIVE], fps=47))
    state = host.wait("dual", lambda s: ready(s, PIXEL, LIVE) and len(s["children"]) == 2)
    host.native()
    assert start["pets"][0]["instance"] not in {pet["instance"] for pet in state["pets"]}
    if args.steady_seconds:
        steady(host, args.steady_seconds)
    sender = input_probe(host, state, args.extensions or args.project / "bandori_core")
    old = next(p for p in state["pets"] if p["character"] == "anon")
    host.children[int(old["instance"].rsplit("-", 1)[1])].kill()
    host.wait("crash recovery", lambda s: ready(s, PIXEL, LIVE) and old["instance"] not in [
        p["instance"] for p in s["pets"]])
    host.call("config.patch", changes=dict(models=[LIVE], character="anon", costume=LIVE["costume"]))
    host.wait("switched", lambda s: ready(s, LIVE) and len(s["children"]) == 1)
    host.call("radial.open", character="anon", x=300, y=300)
    host.wait("radial", lambda s: "anon" in s["radial"])
    host.call("chat.open", character="anon")
    host.wait("chat", lambda s: active(s, "chat"))
    host.call("config.patch", changes=dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=True,
                                          ai_event_overlay_enabled=True, compact_ai_window_show_on_hover=False))
    assert sender.send(['AI_EVENT\t{"character":"anon","state":"thinking","text":"offline probe"}'])
    host.wait("compact", lambda s: active(s, "compact") and s["compact"].get("anon", {}).get("visible")
              and s["compact"]["anon"]["instance"] == s["pets"][0]["instance"])
    del sender
    host.native()
    for _ in range(2):
        host.call("settings.open")
        host.wait("settings", lambda s: active(s, "settings"))
        host.call("settings.close")
        host.wait("settings exited", lambda s: all(c["kind"] != "settings" for c in s["children"]))
    host.native()
    stats = host.call("diagnostics.ipc")
    print("stats", stats)
    assert not any(stats[k] for k in ("dropped_reliable", "read_errors", "publish_errors", "event_overflow",
                                      "rejected_malformed", "rejected_route"))
    assert stats["rejected"] == stats["rejected_retired"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path)
    parser.add_argument("--project", type=Path, default=ROOT)
    parser.add_argument("--extensions", type=Path)
    parser.add_argument("--steady-seconds", type=int, default=0)
    parser.add_argument("--startup-only", action="store_true")
    parser.add_argument("--safe-mode", action="store_true")
    args = parser.parse_args()
    if args.steady_seconds < 0:
        parser.error("steady time must be nonnegative")
    args.project = args.project.resolve(strict=True)
    if not args.program:
        args.program = args.project / "native/pet_backend/target/release" / (
            "BandoriPet.exe" if os.name == "nt" else "BandoriPet")
    tag = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    side = args.project / ".runtime" / "python-extensions" / tag / "bandori_core"
    if not args.extensions and side.is_dir():
        args.extensions = side
    with tempfile.TemporaryDirectory(prefix="Bandori 主机 test ") as tmp:
        folder = Path(tmp)
        env = prepare(folder, args.extensions, args.project)
        host = Host(args.program.resolve(strict=True), folder, env, safe_mode=args.safe_mode)
        try:
            exercise(host, args)
        finally:
            host.close()
        if not args.startup_only:
            reboot = Host(args.program.resolve(strict=True), folder, env, safe_mode=args.safe_mode)
            try:
                reboot.wait("restart on persisted Live2D selection", lambda s: ready(s, LIVE))
                assert reboot.call("config.get", key="fps")["value"] == 47
                reboot.native()
            finally:
                reboot.close()


if __name__ == "__main__":
    main()
