"""Release loopback benchmark. Run from a checkout containing the baseline commit."""
from concurrent.futures import ThreadPoolExecutor
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import platform
import socket
from statistics import median
import subprocess
import sys
import threading
import time
import types

import psutil

ROOT = Path(__file__).resolve().parents[1]
BASE = "9f505ac4645e34bd7305050b40db5dbed193b914"
sys.path.insert(0, str(ROOT))


def wire(size, width):
    frame = b'data: {"choices":[{"delta":{"content":"' + b"x" * width + b'"}}]}\n\n'
    return frame * (size // width) + b"data: [DONE]\n\n"


class Server(ThreadingHTTPServer):
    request_queue_size = 64
    connections = 0

    def get_request(self):
        connection = super().get_request()
        self.connections += 1
        return connection


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError):
            pass  # concurrent clients may retire idle keep-alive sockets

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        name = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
        data = self.server.cases[name]
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            if name in ("pause", "cancel"):
                end = data.index(b"\n\n") + 2
                self.wfile.write(data[:end])
                time.sleep(0.2 if name == "cancel" else 0.04)
                data = data[end:]
            self.wfile.write(data)
        except OSError:
            pass


def timed(fn, n):
    samples = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return median(samples)


def measure(backend, url):
    from bandori_llm import llm_manager as module
    from bandori_core import _pet_llm

    if backend == "legacy":
        for name in ("llm_api_compat", "llm_manager"):
            module = types.ModuleType(f"bandori_llm.{name}")
            sys.modules[module.__name__] = module
            source = subprocess.check_output(["git", "show", f"{BASE}:bandori_llm/{name}.py"], cwd=ROOT)
            exec(compile(source, f"legacy_{name}.py", "exec"), module.__dict__)
    else:
        assert _pet_llm.BACKEND == "rust-pet-llm"

    def worker(name):
        return module.LLMStreamWorker(url, "dummy", name, [])

    def run(name):
        w = worker(name)
        first = []
        w.chunk_received.connect(lambda *_: first.append(time.perf_counter()) if not first else None)
        start = time.perf_counter()
        w._stream_once([], False)
        assert w._full_text and first
        return (first[0] - start) * 1000

    def cancel():
        w = worker("cancel")
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(w._stream_once, [], False)
            deadline = time.monotonic() + 3
            while w._active_response is None:
                if time.monotonic() > deadline:
                    raise TimeoutError
                time.sleep(0.001)
            time.sleep(0.02)
            start = time.perf_counter()
            w.cancel()
            try:
                future.result(3)
            except (OSError, ValueError, AttributeError):
                pass
            return (time.perf_counter() - start) * 1000

    small = wire(4096, 1)

    def replay(step):
        if backend == "legacy":
            w = worker("small")
            buf = b""
            for pos in range(0, len(small), step):
                buf += small[pos:pos + step]
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    w._process_line(line.decode())
            assert len(w._full_text) == 4096
        else:
            decoder = _pet_llm.Replay()
            w = worker("small")
            total = 0
            for pos in range(0, len(small), step):
                batch, _ = decoder.feed(small[pos:pos + step], False)
                w._apply_batch(batch)
                total += len(batch)
            decoder.feed(b"", True)
            assert total == len(w._full_text) == 4096

    process = psutil.Process()
    handles = process.num_handles if sys.platform == "win32" else process.num_fds
    run("10")
    result = {"worker_us": timed(lambda: worker("10"), 100) * 1000}
    class Prepared(Exception):
        pass

    def prepared(*_):
        raise Prepared

    def create():
        w = worker("10")
        w._open_response = prepared
        try:
            w._stream_once([], False)
        except Prepared:
            return
        raise AssertionError("Transport boundary not reached")

    result["prepare_us"] = timed(create, 100) * 1000
    for name in ["10", "100", "1024", "small"]:
        result[name + "_ms"] = timed(lambda: run(name), 7)
    result["first_ms"] = median(run("pause") for _ in range(9))
    result["cancel_ms"] = median(cancel() for _ in range(5))
    result["replay_bytes"] = len(small)
    for step in [4096, 37]:
        result[f"replay_{step}_ms"] = timed(lambda: replay(step), 7)
    if backend == "rust":
        decoder = _pet_llm.Replay()
        result["ffi_4096_batch_ms"] = timed(lambda: _pet_llm.Replay().feed(small, True), 10)
        result["empty_ffi_us"] = timed(lambda: decoder.feed(b"", False), 2000) * 1000

    for count in [1, 5, 20]:
        with ThreadPoolExecutor(count) as pool:
            list(pool.map(run, ["10"] * count))
            start = time.perf_counter()
            list(pool.map(run, ["10"] * 100))
            result[f"rps_{count}"] = 100 / (time.perf_counter() - start)

    gc.collect()
    result["handles_before"] = handles()
    result["threads_before"] = process.num_threads()
    rss = [process.memory_info().rss]
    cpu = time.process_time()
    start = time.perf_counter()
    for _ in range(100):
        run("100")
        rss.append(process.memory_info().rss)
    result["cpu_ms"] = (time.process_time() - cpu) * 1000
    result["cpu_percent"] = result["cpu_ms"] / (10 * (time.perf_counter() - start))
    gc.collect()
    time.sleep(0.3)
    result["handles_after"] = handles()
    result["threads_after"] = process.num_threads()
    result["peak_sample_mib"] = max(*rss, process.memory_info().rss) / 2**20
    if hasattr(process.memory_info(), "peak_wset"):
        result["peak_process_mib"] = process.memory_info().peak_wset / 2**20
    result["rss_before_mib"] = rss[0] / 2**20
    result["rss_after_mib"] = process.memory_info().rss / 2**20
    return {k: round(v, 3) for k, v in result.items()}


def main():
    if len(sys.argv) > 1:
        print(json.dumps(measure(sys.argv[1], f"http://127.0.0.1:{int(sys.argv[2])}/v1")))
        return
    result = {"baseline": BASE, "python": platform.python_version(), "platform": platform.system()}
    with Server(("127.0.0.1", 0), Handler) as server:
        server.cases = {str(n): wire(n * 1024, 1024) for n in (10, 100, 1024)}
        server.cases.update(small=wire(4096, 1), pause=wire(128, 64), cancel=wire(128, 64))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        for backend in ("legacy", "rust"):
            server.connections = 0
            output = subprocess.check_output([sys.executable, __file__, backend, str(server.server_port)])
            result[backend] = json.loads(output.splitlines()[-1])
            result[backend]["connections"] = server.connections
        server.shutdown()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
