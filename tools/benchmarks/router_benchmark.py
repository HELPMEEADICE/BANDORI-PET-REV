"""Run native v1 IPC traffic through a Rust router or the pinned Python main loop.

Use --project to select a trusted checkout with its own built extension.
The old checkout is used only for measurement, never during normal startup.
"""
import argparse
import ast
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import sysconfig
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

import psutil
from PySide6.QtCore import QCoreApplication, QProcess, QTimer, Qt
from shiboken6 import isValid

ROOT = Path(__file__).resolve().parents[2]
PEER = ROOT / "native/pet_backend/target/release/examples" / ("router_load.exe" if os.name == "nt" else "router_load")
BASELINE = "888f7592b5d4ebf5f1f168db93121979ce3266bf"
BASELINE_MAIN_SHA256 = "3c64fe6978283083da666acb154b6d61eaac9e788a3bc9eeddc87a22cba840c8"


class PythonRelay:
    """Run the actual main.py timer and routing functions without bootstrap_app or UI."""
    def __init__(self, project, app):
        source = (project / "main.py").read_text(encoding="utf-8")
        if hashlib.sha256(source.encode()).hexdigest() != BASELINE_MAIN_SHA256:
            raise ValueError(f"--baseline requires the checkout at {BASELINE}")
        from bandori_core import ipc_bus, shared_memory_ipc
        from bandori_core.settings_bus import SettingsIngress, SettingsRelay

        tree = ast.parse(source)
        names = {"init_ipc_server", "stop_ipc_server", "read_ipc_messages", "touch_ipc_peer",
                 "handle_ipc_line", "is_registered_pet_peer", "broadcast_ipc_line",
                 "prune_ipc_peers", "remove_ipc_peers", "broadcast_offline_pet_characters"}
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        functions = [n for n in main.body if isinstance(n, ast.FunctionDef) and n.name in names]

        class CountedQueue(shared_memory_ipc.SharedMemoryLineQueue):
            reads = received = publishes = 0

            def read_available(self, max_messages=None):
                result = super().read_available(max_messages)
                self.reads += 1
                self.received += len(result)
                return result

            def publish(self, line):
                self.publishes += 1
                return super().publish(line)

        self.queues = {"lock": threading.RLock(), "peers": {}}
        scope = dict(vars(ipc_bus), **vars(shared_memory_ipc))
        scope.update(app=app, json=json, time=time, QTimer=QTimer, isValid=isValid,
                     ipc_ref=self.queues, main_peer_id="main-load", native_services_ref={},
                     children=SimpleNamespace(shutting_down=False), SharedMemoryLineQueue=CountedQueue)
        exec(compile(ast.Module(body=functions, type_ignores=[]), "main.py", "exec"), scope)
        scope["settings_ingress"] = SettingsIngress(None, scope["read_ipc_messages"], None)
        scope["settings_relay"] = SettingsRelay(scope["broadcast_ipc_line"])
        self.close = scope["stop_ipc_server"]
        scope["init_ipc_server"]()

    def stats(self):
        q = self.queues
        incoming, reliable = q["inbound"], q["reliable_inbound"]
        outgoing, control = q["outbound"], q["control"]
        return {
            "python_received": incoming.received + reliable.received,
            "python_realtime": incoming.received,
            "pyo3_data_calls": incoming.reads + reliable.reads + outgoing.publishes + control.publishes,
            "coalesced": incoming.received - outgoing.publishes,
            "dropped_transient": incoming.dropped_messages,
            "dropped_reliable": reliable.dropped_messages,
        }


def measure(args, app, pets, hz):
    from bandori_core import _pet_ipc, ipc_bus
    from bandori_core.mapped_memory import queue_file_path

    gc.collect()
    os.environ["BANDORI_PET_IPC_SERVER_NAME"] = f"load-{uuid.uuid4().hex}"
    keys = [ipc_bus.ipc_inbound_queue_key(), ipc_bus.ipc_reliable_inbound_queue_key(),
            ipc_bus.ipc_broadcast_queue_key(), ipc_bus.ipc_control_queue_key()]
    paths = [str(queue_file_path(key)) for key in keys]
    process = psutil.Process()
    existing_threads = {t.id for t in process.threads()}
    if args.baseline:
        router = PythonRelay(args.project, app)
    elif args.defaults:
        router = _pet_ipc.NativeRouter(paths, "main-load", [])
    else:
        router = _pet_ipc.NativeRouter(paths, "main-load", [], [8, 32, 8, 8])

    # Native measurement runs a Qt loop with no Python polling. Count actual
    # Python-to-extension calls there, excluding setup and post-run diagnostics.
    # Avoid profiling the much busier legacy loop. CountedQueue records its
    # read_batch and publish calls directly instead.
    calls = 0

    def count_calls(_frame, event, arg):
        nonlocal calls
        if event == "c_call" and isinstance(arg.__self__, (_pet_ipc.NativeQueue, _pet_ipc.NativeRouter)):
            calls += 1

    watchdog = QTimer()
    watchdog.setTimerType(Qt.TimerType.PreciseTimer)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(app.quit)
    peer = QProcess()
    peer.finished.connect(app.quit)
    try:
        before = {t.id: t.user_time + t.system_time for t in process.threads()}
        router_threads = before.keys() - existing_threads if not args.baseline else set()
        cpu, main_cpu, start = time.process_time(), time.thread_time(), time.perf_counter()
        if pets:
            watchdog.start((args.seconds + 15) * 1000)
            peer.start(str(args.peer), [*paths, str(pets), str(hz), str(args.seconds)])
            if not peer.waitForStarted(5000):
                raise RuntimeError(peer.errorString())
        else:
            watchdog.start(args.seconds * 1000)
        if not args.baseline:
            sys.setprofile(count_calls)
        try:
            app.exec()
        finally:
            if not args.baseline:
                sys.setprofile(None)
        elapsed = time.perf_counter() - start
        cpu, main_cpu = time.process_time() - cpu, time.thread_time() - main_cpu
        worker_cpu = sum(t.user_time + t.system_time - before[t.id] for t in process.threads()
                         if t.id in router_threads)
        rss = process.memory_info().rss
        if peer.state() != QProcess.ProcessState.NotRunning:
            raise TimeoutError("load peer timed out")
        if peer.exitCode() or peer.exitStatus() != QProcess.ExitStatus.NormalExit:
            raise RuntimeError(bytes(peer.readAllStandardError()).decode(errors="replace"))
        traffic = json.loads(bytes(peer.readAllStandardOutput())) if pets else {}
        stats = router.stats()
        if not args.baseline:
            stats["router_received"] = stats.pop("received")
            events = router.drain()
            stats.update(python_received=len(events),
                         python_realtime=sum(line.startswith(("LIP\t", "PEER_POS\t")) for _, line in events),
                         pyo3_data_calls=calls)
        return {
            "pets": pets, "hz": hz, "wall_s": elapsed, "cpu_s": cpu,
            "main_thread_s": main_cpu, "router_thread_s": worker_cpu,
            "router_threads": len(router_threads), "rss_mib": rss / 2**20,
            "cpu_pct": 100 * cpu / elapsed,
            "pyo3_data_calls_per_s": stats["pyo3_data_calls"] / elapsed,
            **stats, **traffic,
        }
    finally:
        watchdog.stop()
        if peer.state() != QProcess.ProcessState.NotRunning:
            peer.kill()
            peer.waitForFinished(5000)
        router.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=ROOT)
    parser.add_argument("--peer", type=Path, default=PEER)
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", action="store_true", help="Use the Python relay in an old checkout")
    mode.add_argument("--defaults", action="store_true", help="Use the new router's production ring sizes")
    args = parser.parse_args()
    if not 1 <= args.seconds <= 120 or args.repeats < 1 or not args.peer.is_file():
        parser.error("check seconds, repeats and the release router_load binary")
    sys.path.insert(0, str(args.project.resolve()))
    from bandori_core import _pet_ipc

    app = QCoreApplication([])
    extension = Path(_pet_ipc.__file__)
    tag = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    approved = {(args.project / "bandori_core").resolve()}
    if not args.baseline:
        approved.add((args.project.resolve() / ".runtime" / "python-extensions" / tag / "bandori_core"))
    if extension.resolve().parent not in approved:
        raise RuntimeError(f"wrong extension loaded: {extension}")
    report = {
        "platform": platform.platform(), "processor": platform.processor(), "python": sys.version,
        "mode": BASELINE if args.baseline else ("native_default" if args.defaults else "native_matched"),
        "extension_sha256": hashlib.sha256(extension.read_bytes()).hexdigest(),
        "peer_sha256": hashlib.sha256(args.peer.read_bytes()).hexdigest(),
        "seconds": args.seconds, "results": [],
    }
    with tempfile.TemporaryDirectory(prefix="router-load-") as directory:
        tempfile.tempdir = directory
        try:
            for repeat in range(args.repeats):
                for pets, hz in [(0, 0), (1, 60), (3, 60), (3, 240)]:
                    row = dict(repeat=repeat, **measure(args, app, pets, hz))
                    print(json.dumps(row), flush=True)
                    report["results"].append(row)
        finally:
            tempfile.tempdir = None
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
