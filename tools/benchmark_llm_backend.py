"""Run the release Rust transport against a loopback-only SSE fixture.

Build with cargo build --manifest-path native/chat/Cargo.toml -p pet-agent
--release --example llm_bench. A trusted original checkout may be supplied via
--baseline for a separate process running its unchanged Python driver.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import socket
from statistics import median
import subprocess
import sys
import threading
import time

import psutil

ROOT = Path(__file__).resolve().parents[1]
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


def adapter_times():
    """Measure only FFI overhead. Avoid charging this Python process to Rust."""
    from bandori_core import _pet_llm
    if not Path(_pet_llm.__file__).resolve().is_relative_to(ROOT):
        raise RuntimeError("PyO3 extension belongs to another checkout")
    small = wire(4096, 1)
    decoder = _pet_llm.Replay()
    return {
        "ffi_4096_batch_ms": timed(lambda: _pet_llm.Replay().feed(small, True), 10),
        "empty_ffi_us": timed(lambda: decoder.feed(b"", False), 2000) * 1000,
    }


def measure(program, port):
    with subprocess.Popen([program, str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as child:
        watchdog = threading.Timer(180, child.kill)
        watchdog.start()
        try:
            def query(command):
                child.stdin.write(command + "\n")
                child.stdin.flush()
                reply = child.stdout.readline()
                if not reply:
                    raise RuntimeError(f"Native benchmark stopped during {command}")
                return json.loads(reply)

            result = query("measure")
            process = psutil.Process(child.pid)
            handles = process.num_handles if sys.platform == "win32" else process.num_fds

            def cpu_time():
                cpu = process.cpu_times()
                return cpu.user + cpu.system

            result["handles_before"] = handles()
            result["threads_before"] = process.num_threads()
            rss = [process.memory_info().rss]
            cpu = cpu_time()
            start = time.perf_counter()
            for _ in range(100):
                if query("sample") is not True:
                    raise RuntimeError("Missing 100 KiB sample")
                rss.append(process.memory_info().rss)
            result["cpu_ms"] = (cpu_time() - cpu) * 1000
            result["cpu_percent"] = result["cpu_ms"] / (10 * (time.perf_counter() - start))
            time.sleep(0.3)
            result["handles_after"] = handles()
            result["threads_after"] = process.num_threads()
            info = process.memory_info()
            result["peak_sample_mib"] = max(*rss, info.rss) / 2**20
            if hasattr(info, "peak_wset"):
                result["peak_process_mib"] = info.peak_wset / 2**20
            result["rss_before_mib"] = rss[0] / 2**20
            result["rss_after_mib"] = info.rss / 2**20
            child.stdin.close()
            if child.wait(timeout=5) != 0:
                raise RuntimeError("Native benchmark failed to shut down cleanly")
        finally:
            watchdog.cancel()
            if child.poll() is None:
                child.kill()
    return {k: round(v, 3) for k, v in result.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--probe", type=Path)
    parser.add_argument("--adapter", action="store_true", help="Time the optional settings PyO3 adapter")
    options = parser.parse_args()
    directory = Path(os.getenv("CARGO_TARGET_DIR") or ROOT / "native/chat/target")
    program = options.probe or directory / "release/examples" / ("llm_bench.exe" if os.name == "nt" else "llm_bench")
    program = program.resolve(strict=True)
    result = {"python": platform.python_version(), "platform": platform.system(), "probe": str(program)}
    with Server(("127.0.0.1", 0), Handler) as server:
        server.cases = {str(n): wire(n * 1024, 1024) for n in (10, 100, 1024)}
        server.cases.update(small=wire(4096, 1), pause=wire(128, 64), cancel=wire(128, 64))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if options.baseline:
                base = options.baseline.resolve(strict=True)
                script = (base / "tools/benchmark_llm_backend.py").resolve(strict=True)
                if script.samefile(__file__) or not (base / "bandori_llm/llm_manager.py").is_file():
                    parser.error("--baseline must be a separate checkout containing the original driver")
                output = subprocess.check_output([sys.executable, script, "rust", str(server.server_port)],
                                                 cwd=base, timeout=180)
                result["baseline"] = json.loads(output.splitlines()[-1])
                result["baseline"]["connections"] = server.connections
                server.connections = 0
            result["rust"] = measure(program, server.server_port)
            result["rust"]["connections"] = server.connections
            if options.adapter:
                result["settings_adapter"] = adapter_times()
        finally:
            server.shutdown()
            thread.join()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
