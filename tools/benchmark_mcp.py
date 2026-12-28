"""Measure the existing Python MCP API on a worker with a responsive Qt main loop."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import threading
from time import perf_counter as now, process_time
import types

import psutil
import PySide6
from PySide6.QtCore import QCoreApplication, QTimer, Qt

ROOT = Path(__file__).resolve().parents[1]
BASE = "6436a38fc4d86dd086cf594a855ca9f7d5df95d5"
SERVER = str(ROOT / "tools/benchmark_mcp_server.py")
STDIO = dict(command=sys.executable, args=["-S", SERVER], timeout_seconds=30, max_concurrency=128)
SIZES = [128, 1024, 10240, 102400, 1048576, 2097152]
SELF = psutil.Process()
sys.path.insert(0, str(ROOT))


def load_bridge(old):
    if old:
        path = "bandori_tools/mcp_bridge.py"
        source = subprocess.check_output(["git", "show", f"{BASE}:{path}"], cwd=ROOT)
        module = types.ModuleType("baseline_mcp_bridge")
        exec(compile(source, path, "exec"), module.__dict__)
        return module
    from bandori_tools import mcp_bridge

    return mcp_bridge


def sample(p=SELF):
    with p.oneshot():
        mem = p.memory_info()
        cpu = p.cpu_times()
        return dict(
            rss=mem.rss,
            peak_rss=getattr(mem, "peak_wset", None),
            threads=p.num_threads(),
            handles=p.num_handles() if sys.platform == "win32" else p.num_fds(),
            cpu_s=cpu.user + cpu.system,
            tcp=len(p.net_connections("tcp")),
            children=len(p.children()),
        )


def stats(seconds):
    ms = sorted(x * 1000 for x in seconds)
    return dict(
        n=len(ms),
        mean_ms=statistics.mean(ms),
        max_ms=max(ms),
        **{f"p{p}_ms": ms[math.ceil(len(ms) * p / 100) - 1] for p in (50, 95, 99)},
    )


def measure(rows, key, action, count=30, size=0, workers=1):
    gate = threading.Barrier(workers, timeout=30)

    def call(n):
        if workers > 1:
            gate.wait()
        values = []
        for _ in range(n):
            t = now()
            action()
            values.append(now() - t)
        return values

    with ThreadPoolExecutor(max_workers=workers) as pool:

        def batch(n):
            if workers > 1:
                return [v for vs in pool.map(call, [n // workers] * workers) for v in vs]
            return call(n)

        batch(min(count, max(2, workers)))
        trials = []
        cpu = process_time()
        start = now()
        values = []
        for _ in range(3):
            trial = batch(count)
            trials.append(statistics.mean(trial) * 1000)
            values.extend(trial)
        wall = now() - start
        cpu = process_time() - cpu
    rows[key] = dict(
        **stats(values),
        cpu_s=cpu,
        cpu_pct=100 * cpu / wall,
        wall_s=wall,
        rps=len(values) / wall,
        mib_s=size * len(values) / wall / 2**20,
        trial_mean_ms=trials,
    )


def validated(value, expected):
    if value != expected:
        raise ValueError("unexpected MCP result")


def calls(rows, kind, call):
    for size in SIZES:
        value = "x" * size
        measure(
            rows,
            f"{kind}/{size}",
            lambda: validated(call("echo", {"data": value}), value),
            100 if size < 102400 else 7,
            size,
        )


def protocol(rows, bridge):
    for size in SIZES:
        msg = {"jsonrpc": "2.0", "id": 123, "result": "x" * size}
        payload = json.dumps(msg).encode()
        n = 30 if size < 102400 else 5
        measure(rows, f"json/{size}", lambda: validated(json.loads(json.dumps(msg)), msg), n, size)
        for kind, wire in (
            ("ndjson", payload + b"\n"),
            ("length", f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload),
        ):

            def parse():
                buf = b""
                for i in range(0, len(wire), 4096):
                    out, buf = bridge._extract_stdio_message(buf + wire[i : i + 4096])
                validated((out, buf), (msg, b""))

            measure(rows, f"{kind}/{size}", parse, n if size < 1048576 else 1, size)
        wire = "data: " + payload.decode() + "\n\n"
        measure(
            rows,
            f"sse_decode/{size}",
            lambda: validated(bridge._parse_http_response(wire, 123), msg),
            n,
            size,
        )


@contextmanager
def http_server():
    with subprocess.Popen(
        [sys.executable, "-S", SERVER, "--http"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:

        def connections():
            child.stdin.write("stats\n")
            child.stdin.flush()
            return int(child.stdout.readline())

        try:
            yield f"http://127.0.0.1:{int(child.stdout.readline())}", psutil.Process(child.pid), connections
        finally:
            child.stdin.close()
            child.wait(timeout=10)


def interruption(call, timeout=False, event_factory=threading.Event):
    event = event_factory()
    stamp = []

    def cancel():
        stamp.append(now())
        event.set()

    if timeout:
        stamp.append(now() + 1)
        expected = TimeoutError
    else:
        threading.Timer(0.013, cancel).start()
        expected = InterruptedError
    try:
        call("hang", {}, event)
    except expected:
        return now() - stamp[0]
    raise AssertionError("hang did not interrupt")


def run(data, bridge, old, ticks):
    rows = data["measurements"] = {}
    data["start"] = sample()
    first_tick = len(ticks)
    init, close = [], []
    for i in range(12):
        t = now()
        c = bridge.StdioMcpClient(STDIO)
        init.append(now() - t)
        t = now()
        c.close()
        close.append(now() - t)
    rows["stdio_first_ms"] = init[0] * 1000
    rows["stdio_init"] = stats(init[2:])
    rows["stdio_close"] = stats(close[2:])
    with bridge.StdioMcpClient(STDIO) as c:
        server = SELF.children()[0]
        measure(rows, "stdio_list", c.list_tools)
        calls(rows, "stdio", c.call_tool)
        data["stdio_client"] = sample()
        data["stdio_server"] = sample(server)
        for level in (1, 5, 20, 50, 100):
            measure(
                rows,
                f"parallel/{level}",
                lambda: validated(c.call_tool("echo", {"data": "x" * 128}), "x" * 128),
                max(500, level * 20),
                128,
                level,
            )
    data["after_stdio"] = sample()
    with http_server() as (url, proc, connections):
        for kind in ["http", "sse"]:
            config = dict(url=f"{url}/{kind}", timeout_seconds=30)
            t = now()
            bridge._list_http_tools(config)
            rows[f"{kind}_first_list_ms"] = (now() - t) * 1000
            before = connections()
            measure(rows, f"{kind}_list", lambda: bridge._list_http_tools(config))
            calls(rows, kind, lambda name, args: bridge._call_http_tool(config, name, args))
            data[f"{kind}_new_tcp_after_init"] = connections() - before
        data["http_client"] = sample()
        data["http_server"] = sample(proc)
        data["http_total_tcp"] = connections()
        last_tick = len(ticks)
        data["qt_5ms_tick_gap"] = stats(
            [b - a for a, b in zip(ticks[first_tick : last_tick - 1], ticks[first_tick + 1 : last_tick])]
        )
        config = dict(url=f"{url}/http", timeout_seconds=30)
        delays = [interruption(lambda *args: bridge._call_http_tool(config, *args)) for _ in range(22)]
        rows["http_cancel"] = stats(delays[1:])
        bridge.close_mcp_clients()
    for kind in ["cancel", "timeout"]:
        delays = []
        for i in range(22 if kind == "cancel" else 4):
            with bridge.StdioMcpClient(dict(STDIO, timeout_seconds=1)) as c:
                delays.append(interruption(c.call_tool, kind == "timeout"))
        rows[kind] = stats(delays[1:])
    data["end"] = sample()
    if old:
        protocol(rows, bridge)
    payload = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    measure(rows, "bridge_decode", lambda: bridge._extract_stdio_message(payload), 10000)
    if not old:
        # Additional production signal measurement outside the common workload.
        with bridge.StdioMcpClient(STDIO) as client:
            delays = [interruption(client.call_tool, event_factory=bridge.McpCancelEvent) for _ in range(101)]
            rows["native_cancel"] = stats(delays[1:])
            validated(client.call_tool("echo", {"data": "ok"}), "ok")


def stress(data, bridge, seconds):
    """Fail on any wrong result or unexpected exception. Keep sampled history bounded."""
    data["start"] = sample()
    delays = []
    for _ in range(100):
        with bridge.StdioMcpClient(STDIO) as client:
            validated(client.call_tool("echo", {"data": "ok"}), "ok")
            delays.append(interruption(client.call_tool))
    data["startup_cancel_close"] = stats(delays)
    data["after_cycles"] = sample()
    levels = (1, 5, 20, 50, 100)
    history = data["history"] = []
    payload = "x" * 1024
    stdio = http = 0
    with bridge.StdioMcpClient(STDIO) as client:
        child = SELF.children()[0]
        with http_server() as (url, server, connections):
            configs = [dict(url=f"{url}/{kind}", timeout_seconds=30) for kind in ["http", "sse"]]
            for config in configs:
                bridge._list_http_tools(config)

            def burst(_):
                gate.wait()
                for _ in range(16):
                    validated(client.call_tool("echo", {"data": payload}), payload)

            start = now()
            for i, level in enumerate(levels, 1):
                deadline = start + seconds * i / len(levels)
                gate = threading.Barrier(level, timeout=30)
                with ThreadPoolExecutor(level) as pool:
                    report = now() + 30
                    while now() < deadline:
                        list(pool.map(burst, range(level)))
                        stdio += level * 16
                        config = configs[http % 2]
                        validated(bridge._call_http_tool(config, "echo", {"data": payload}), payload)
                        http += 1
                        if now() >= report:
                            history.append(
                                dict(
                                    seconds=now() - start,
                                    workers=level,
                                    stdio=stdio,
                                    http=http,
                                    client=sample(),
                                    accepted_tcp=connections(),
                                )
                            )
                            report += 30
                point = dict(
                    seconds=now() - start,
                    workers=0,
                    stdio=stdio,
                    http=http,
                    client=sample(),
                    accepted_tcp=connections(),
                    stdio_server=sample(child),
                    http_server=sample(server),
                )
                history.append(point)
                print(f"After {level} callers: {stdio} stdio and {http} HTTP/SSE calls", flush=True)
            data["elapsed_s"] = now() - start
            bridge.close_mcp_clients()
    data["end"] = sample()


def paired(data, bridge):
    """Alternate equal batches on two warm child processes to control for scheduler drift."""
    data["baseline"] = BASE
    old = load_bridge(True)
    rows = data["measurements"] = {}
    data["calls_per_batch"] = 500
    with old.StdioMcpClient(STDIO) as previous, bridge.StdioMcpClient(STDIO) as current:
        clients = {"python": previous, "rust": current}
        for size in (0, 128, 1024, 10240):
            value = "x" * size

            def call(c):
                if size:
                    validated(c.call_tool("echo", {"data": value}), value)
                else:
                    validated(c.list_tools()[0]["name"], "echo")

            for client in clients.values():
                for _ in range(20):
                    call(client)
            samples = {key: [] for key in clients}
            for key in ["python", "rust", "rust", "python"] * 5:
                client = clients[key]
                t = now()
                for _ in range(data["calls_per_batch"]):
                    call(client)
                samples[key].append((now() - t) * 1e6 / data["calls_per_batch"])
            rows[f"stdio/{size}" if size else "stdio_list"] = {
                key: dict(batch_us=values, median_us=statistics.median(values))
                for key, values in samples.items()
            }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--paired", action="store_true", help="compare stdio using ABBA scheduling")
    parser.add_argument("--stress", type=int, metavar="SECONDS", help="run sustained mixed traffic, e.g. 600")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.paired and (args.baseline or args.stress):
        parser.error("--paired is a separate measurement of both clients")
    app = QCoreApplication([])
    bridge = load_bridge(args.baseline)
    data = dict(
        sha=BASE
        if args.baseline
        else subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        platform=platform.platform(),
        python=sys.version,
        qt=PySide6.__version__,
        psutil=psutil.__version__,
        cpu=platform.processor(),
        cores=psutil.cpu_count(logical=False),
        ram=psutil.virtual_memory().total,
    )
    if not args.baseline:
        from bandori_core import _pet_mcp

        validated(_pet_mcp.BACKEND, "rust-pet-mcp")
        data["extension_sha256"] = hashlib.sha256(Path(_pet_mcp.__file__).read_bytes()).hexdigest()
    ticks = [now()]
    timer = QTimer()
    timer.setTimerType(Qt.PreciseTimer)
    if not args.stress and not args.paired:
        timer.timeout.connect(lambda: ticks.append(now()))
    timer.start(100 if args.stress else 5)
    with ThreadPoolExecutor(1) as pool:
        if args.stress:
            future = pool.submit(stress, data, bridge, args.stress)
        elif args.paired:
            future = pool.submit(paired, data, bridge)
        else:
            future = pool.submit(run, data, bridge, args.baseline, ticks)
        timer.timeout.connect(lambda: app.quit() if future.done() else None)
        app.exec()
        future.result()
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
