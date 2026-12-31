"""Identical loopback requests to a disposable Python or native service."""
import argparse
import http.client
import json
from pathlib import Path
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time


def measure(port, token, n, diagnose):
    timings = []
    stages = []
    for i in range(n + 20):
        start = time.perf_counter_ns()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            if diagnose:
                client.connect()
                connected = time.perf_counter_ns()
            client.request("POST", "/ai-event", b'{"state":"thinking","text":"offline"}',
                           {"Content-Type": "application/json", "X-Bandori-Token": token})
            if diagnose:
                sent = time.perf_counter_ns()
            response = client.getresponse()
            if diagnose:
                received = time.perf_counter_ns()
            assert response.status == 200
            assert json.loads(response.read()) == {"ok": True}
        finally:
            client.close()
        elapsed = time.perf_counter_ns() - start
        if i >= 20:
            timings.append(elapsed / 1_000_000)
            if diagnose:
                stages.append([(connected - start) / 1e6, (sent - connected) / 1e6,
                               (received - sent) / 1e6, (start + elapsed - received) / 1e6])
    q = statistics.quantiles(timings, n=100, method="inclusive")
    results = {"n": n, "p50_ms": q[49], "p95_ms": q[94], "p99_ms": q[98]}
    if diagnose:
        results["p95_connect_send_receive_close"] = [
            statistics.quantiles(col, n=100, method="inclusive")[94] for col in zip(*stages)
        ]
        results["p99_connect_send_receive_close"] = [
            statistics.quantiles(col, n=100, method="inclusive")[98] for col in zip(*stages)
        ]
        # Inspect the same requests that contributed to the end-to-end tail.
        # The quantiles of individual TCP phases need not be additive.
        tail = [parts for elapsed, parts in zip(timings, stages) if elapsed >= q[98]]
        results["tail_connect_send_receive_close"] = [
            statistics.median(col) for col in zip(*tail)
        ]
    print(json.dumps(results))


def run(args):
    token = secrets.token_urlsafe(18)
    if args.baseline:
        sys.path.insert(0, str(args.baseline.resolve()))
        from bandori_services.ai_status_server import AiStatusHttpServer
        events = []
        server = AiStatusHttpServer(0, token, events.append)
        server.start()
        try:
            measure(server._server.server_address[1], token, args.requests, args.diagnose)
            assert len(events) == args.requests + 20
        finally:
            server.stop()
        return
    with tempfile.TemporaryDirectory() as folder:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        conf = {"ai_status_port_enabled": True, "ai_status_token": token, "ai_status_port": port}
        Path(folder, "config.json").write_text(json.dumps(conf), encoding="utf-8")
        with subprocess.Popen([str(args.native.resolve())], cwd=folder, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                assert proc.stdout.readline().strip() == "ready"
                measure(port, token, args.requests, args.diagnose)
                proc.stdin.write("exit\n")
                proc.stdin.flush()
                assert proc.wait(timeout=5) == 0
                assert int(proc.stdout.readline()) == args.requests + 20
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--baseline", type=Path)
    group.add_argument("--native", type=Path)
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--diagnose", action="store_true", help="time TCP connection separately")
    run(parser.parse_args())
