import os
import subprocess
import threading
import unittest
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import time

import psutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import bandori_tools.mcp_bridge as mcp_bridge
from bandori_tools.agent_cli import program


def server_response(frame):
    with tempfile.TemporaryDirectory() as cwd:
        env = dict(os.environ, BANDORI_PET_DATA_DIR=cwd, BANDORI_PET_ROOT=cwd)
        return subprocess.run([program("bandori-mcp-server")], input=frame, capture_output=True,
                              cwd=cwd, env=env, timeout=5)



class McpCancellationTests(unittest.TestCase):
    def tearDown(self):
        mcp_bridge.close_mcp_clients()

    def test_server_timeout_is_normalized_for_malformed_and_extreme_values(self):
        self.assertEqual(
            30,
            mcp_bridge._server_timeout_seconds({"timeout_seconds": float("inf")}),
        )
        self.assertEqual(1, mcp_bridge._server_timeout_seconds({"timeout_seconds": -5}))
        self.assertEqual(3600, mcp_bridge._server_timeout_seconds({"timeout_seconds": 9999}))
        self.assertEqual(45, mcp_bridge._server_timeout_seconds({"timeout_seconds": "45"}))

    # Observe the actual wire, cancellation and child lifetime instead of
    # patching the former Python queue, reader thread and Popen internals.
    def server(self, mode="normal"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        script = self.root / "MCP 例.py"
        script.write_text(r"""
import json, os, sys, time
from pathlib import Path

Path("pid").write_text(str(os.getpid()))
mode = sys.argv[1]
if mode == "closed":
    os.close(1)
    time.sleep(10)
for line in sys.stdin.buffer:
    with open("wire", "ab") as out:
        out.write(line)
    r = json.loads(line)
    method = r["method"]
    if method == "initialize":
        if mode == "bad":
            print(json.dumps({"jsonrpc":"2.0","id":r["id"],"error":{"code":-1,"message":"initialization failed"}}), flush=True)
            time.sleep(10)
        result = {"protocolVersion":"2025-06-18"}
    elif method == "tools/call":
        if mode == "broken":
            os.close(0)
        Path("waiting").touch()
        if mode == "broken":
            time.sleep(10)
        continue
    elif method == "tools/list":
        result = {"tools":[]}
    elif method == "notifications/cancelled":
        Path("cancelled").touch()
        continue
    else:
        continue
    print(json.dumps({"jsonrpc":"2.0","id":r["id"],"result":result}), flush=True)
""", encoding="utf-8")
        # The Windows venv redirector keeps its own copy of both pipe ends.
        # These two fixtures must close the last handle while remaining alive.
        command = sys.executable
        if sys.platform == "win32" and mode in {"closed", "broken"}:
            command = getattr(sys, "_base_executable", command)
        return dict(command=command, args=[str(script), mode], cwd=str(self.root), timeout_seconds=3)

    def wait_for(self, name):
        deadline = time.monotonic() + 2
        while not (self.root / name).exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue((self.root / name).exists(), name)

    def assert_reaped(self):
        pid = int((self.root / "pid").read_text())
        deadline = time.monotonic() + 2
        while psutil.pid_exists(pid) and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(psutil.pid_exists(pid))

    def test_stdio_request_stops_when_cancelled(self):
        with mcp_bridge.StdioMcpClient(self.server()) as client, ThreadPoolExecutor(1) as pool:
            event = threading.Event()
            future = pool.submit(client.call_tool, "wait", {}, event)
            self.wait_for("waiting")
            event.set()
            with self.assertRaises(InterruptedError):
                future.result(timeout=1)
            self.wait_for("cancelled")
            self.assertEqual([], client.list_tools())
            wire = [json.loads(line) for line in (self.root / "wire").read_bytes().splitlines()]
            notices = [m for m in wire if m["method"] == "notifications/cancelled"]
            self.assertEqual(1, len(notices))
            self.assertEqual(wire[2]["id"], notices[0]["params"]["requestId"])
            self.assertIn("cancellation", notices[0]["params"]["reason"])
        self.assert_reaped()

    def test_stdio_cancel_still_closes_when_notification_write_fails(self):
        with mcp_bridge.StdioMcpClient(self.server("broken")) as client, ThreadPoolExecutor(1) as pool:
            event = mcp_bridge.McpCancelEvent()
            future = pool.submit(client.call_tool, "wait", {}, event)
            self.wait_for("waiting")
            event.set()
            with self.assertRaises(InterruptedError):
                future.result(timeout=1)
            self.assert_reaped()
            self.assertFalse(client.alive)

    def test_stdio_messages_use_standard_json_lines(self):
        with mcp_bridge.StdioMcpClient(self.server()) as client:
            client.list_tools()
        payload = (self.root / "wire").read_bytes()
        self.assertNotIn(b"Content-Length:", payload)
        self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(["initialize", "notifications/initialized", "tools/list"],
                         [json.loads(line)["method"] for line in payload.splitlines()])

    def test_content_length_header_name_is_case_insensitive(self):
        payload = b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}'
        framed = (
            b"content-length: " + str(len(payload)).encode("ascii")
            + b"\r\n\r\n" + payload
        )

        server = server_response(framed)
        client_message, client_remaining = mcp_bridge._extract_stdio_message(framed)

        self.assertEqual(server.returncode, 0, server.stderr)
        message = json.loads(server.stdout)
        self.assertEqual(message["id"], 7)
        self.assertIn("bandori_health", {tool["name"] for tool in message["result"]["tools"]})
        self.assertEqual(json.loads(payload), client_message)
        self.assertEqual(b"", client_remaining)

    def test_content_length_rejects_negative_size(self):
        framed = b"Content-Length: -1\r\n\r\n{}"

        server = server_response(framed)
        self.assertNotEqual(server.returncode, 0)
        self.assertFalse(server.stdout)
        with self.assertRaises(RuntimeError):
            mcp_bridge._extract_stdio_message(framed)

    def test_content_length_rejects_oversized_frame(self):
        framed = b"Content-Length: 67108865\r\n\r\n{}"

        server = server_response(framed)
        self.assertNotEqual(server.returncode, 0)
        self.assertFalse(server.stdout)
        with self.assertRaises(RuntimeError):
            mcp_bridge._extract_stdio_message(framed)

    def test_stdio_close_terminates_process_before_return(self):
        client = mcp_bridge.StdioMcpClient(self.server())
        client.close()
        self.assertFalse(client.alive)
        self.assert_reaped()
        client.close()

    def test_stdio_initialization_failure_closes_process_and_reader(self):
        with self.assertRaisesRegex(RuntimeError, "initialization failed"):
            mcp_bridge.StdioMcpClient(self.server("bad"))
        self.assert_reaped()

    def test_stdio_reader_start_failure_closes_process(self):
        with self.assertRaises(RuntimeError):
            mcp_bridge.StdioMcpClient(self.server("closed"))
        self.assert_reaped()

    def test_stdio_validation_accepts_user_configured_python_server(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "server.py"
            script.write_text("print('server')", encoding="utf-8")
            command, args, cwd = mcp_bridge._validated_stdio_command({
                "command": sys.executable,
                "args": [str(script)],
                "cwd": temp_dir,
            })

        self.assertEqual(Path(command).resolve(), Path(sys.executable).resolve())
        self.assertEqual(args, [str(script)])
        self.assertEqual(Path(cwd).resolve(), Path(temp_dir).resolve())

    def http_fixture(self, offline):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                r = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(r["method"])
                if offline:
                    self.close_connection = True
                    return
                self.send_response(200 if "id" in r else 202)
                self.end_headers()
                if "id" in r:
                    result = {"protocolVersion": "2025-06-18"} if r["method"] == "initialize" else {"tools": []}
                    self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": r["id"], "result": result}).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return {"url": f"http://127.0.0.1:{server.server_port}"}, calls

    def test_http_transport_failure_is_not_retried_as_initialization(self):
        config, calls = self.http_fixture(True)
        with self.assertRaises(OSError):
            mcp_bridge._list_http_tools(config)
        self.assertEqual(["initialize"], calls)

    def test_http_transport_initializes_before_first_tool_request(self):
        config, calls = self.http_fixture(False)
        self.assertEqual([], mcp_bridge._list_http_tools(config))
        self.assertEqual(["initialize", "notifications/initialized", "tools/list"], calls)

    def test_http_event_stream_selects_response_matching_request_id(self):
        raw = "\n\n".join((
            'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}',
            'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"tools":[]}}',
        ))

        self.assertEqual(
            {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}},
            mcp_bridge._parse_http_response(raw, expected_id=7),
        )

    def test_tool_discovery_stops_on_cancellation(self):
        cancelled = threading.Event()
        cancelled.set()
        config = {"llm_mcp_enabled": True, "_cancel_event": cancelled}
        server = {"enabled": True, "transport": "http", "label": "test"}

        with (
            patch("bandori_tools.mcp_bridge._enabled_servers", return_value=[server]),
            patch("bandori_tools.mcp_bridge._list_server_tools", side_effect=InterruptedError),
        ):
            self.assertEqual(mcp_bridge.mcp_proxy_tools(config), [])


if __name__ == "__main__":
    unittest.main()
