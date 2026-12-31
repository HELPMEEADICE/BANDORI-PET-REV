"""Exercise the production native boundary. All tool subprocesses use temporary roots."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import psutil
import pytest

from bandori_core import _pet_mcp
from bandori_tools import mcp_bridge as bridge

SERVER = r"""
import json, os, sys, time
from pathlib import Path
pid = os.getpid()
with Path("starts").open("a") as out:
    print(pid, file=out)
for line in sys.stdin.buffer:
    r = json.loads(line)
    m = r["method"]
    if m == "initialize":
        result = {"capabilities":{"tools":{}},"protocolVersion":"2025-06-18"}
    elif m == "tools/list":
        result = {"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}
    elif m == "tools/call":
        args = r["params"]["arguments"]
        if "hang" in args:
            Path(str(args["hang"])).touch()
            continue
        if "exit" in args:
            sys.exit(0)
        if "inherit" in args:
            import subprocess
            # A descendant keeps the pipe open after the server exits.
            helper = '''
from pathlib import Path
import os, time
Path("inherited").write_text(str(os.getpid()))
for _ in range(500):
    if Path("release").exists():
        break
    time.sleep(.01)
Path("released").touch()
'''
            subprocess.Popen([sys.executable, "-c", helper], stdin=subprocess.DEVNULL,
                             stdout=sys.stdout, stderr=subprocess.DEVNULL)
            for _ in range(200):
                if Path("inherited").exists():
                    break
                time.sleep(.01)
            sys.exit(0)
        result = {"structuredContent":{"pid":pid, "env":os.getenv("OPT"), "args":args}}
    elif m == "notifications/cancelled":
        with Path("notices").open("a") as out:
            print(r["params"]["requestId"], file=out)
        continue
    else:
        continue
    data = json.dumps({"jsonrpc":"2.0","id":r["id"],"result":result},ensure_ascii=False).encode()
    sys.stdout.buffer.write(b"bad-json\n\nContent-Length: %d\r\n\r\n" % len(data) + data)
    sys.stdout.buffer.flush()
"""


@pytest.fixture
def server(tmp_path):
    script = tmp_path / "MCP with 空格.py"
    script.write_text(SERVER, encoding="utf-8")
    yield dict(transport="stdio", label="test", command=sys.executable, args=[str(script)],
               max_concurrency=128, cwd=str(tmp_path), timeout_seconds=5, require_approval="never")
    bridge.close_mcp_clients()


def wait_until(check):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.005)
    assert check()


def test_native_extension_loaded_and_no_python_reader(server):
    assert _pet_mcp.BACKEND == "rust-pet-mcp"
    assert Path(_pet_mcp.__file__).suffix in (".pyd", ".so")
    before = threading.enumerate()
    with bridge.StdioMcpClient(server) as client:
        assert isinstance(client._handle, _pet_mcp.Handle)
        assert client.list_tools()[0]["name"] == "echo"
        assert not [t for t in threading.enumerate() if t not in before and t.name.startswith("MCP:")]


def test_configured_authentication_and_header_changes_isolate_sessions():
    from bandori_core.config_manager import ConfigManager

    records = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            identity = self.headers["Authorization"], self.headers["X-Profile"]
            records.append((method, identity, self.headers.get("Mcp-Session-Id")))
            self.send_response(200 if "id" in request else 202)
            if method == "initialize":
                self.send_header("Mcp-Session-Id", f"session-{len(records)}")
            self.end_headers()
            if "id" in request:
                result = {"protocolVersion": "2025-06-18"} if method == "initialize" else {"tools": []}
                self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            manager = ConfigManager.__new__(ConfigManager)
            for token, profile in [("a", "p"), ("a", "q"), ("b", "q"), ("a", "p")]:
                manager._data = {"llm_mcp_servers": [dict(
                    transport="http", label="test", url=f"http://127.0.0.1:{http.server_port}",
                    authorization=token, headers={"X-Profile": profile}, max_concurrency=3,
                )]}
                manager._normalize_mcp_servers()
                cfg = manager._data["llm_mcp_servers"][0]
                assert cfg["max_concurrency"] == 3
                assert bridge._list_http_tools(cfg) == []
            assert [r[1:] for r in records if r[0] == "tools/list"] == [
                (("Bearer a", "p"), "session-1"), (("Bearer a", "q"), "session-4"),
                (("Bearer b", "q"), "session-7"), (("Bearer a", "p"), "session-1"),
            ]
            assert all(sid is None for method, _, sid in records if method == "initialize")
        finally:
            bridge.close_mcp_clients()
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("level", [1, 5, 20, 50, 100])
def test_shared_handshake_and_concurrent_routing(server, tmp_path, level):
    def echo(i):
        client = bridge._stdio_client(server)
        data = {"index": i, "message": "🦊 中文 日本語"}
        reply = json.loads(client.call_tool("echo", data))
        assert reply["args"] == data
        return reply["pid"]

    with ThreadPoolExecutor(level) as pool:
        assert len(set(pool.map(echo, range(level * 2)))) == 1
    assert len((tmp_path / "starts").read_text().splitlines()) == 1


def test_pre_cancel_and_batch_abort_preserve_other_requests(server, tmp_path):
    event = bridge.McpCancelEvent()
    event.set()
    client = bridge._stdio_client(server)
    with pytest.raises(InterruptedError):
        client.list_tools(event)
    assert not (tmp_path / "starts").exists()
    events = [bridge.McpCancelEvent() for _ in range(10)]
    with ThreadPoolExecutor(10) as pool:
        futures = [pool.submit(client.call_tool, "echo", {"hang": i}, e) for i, e in enumerate(events)]
        wait_until(lambda: all((tmp_path / str(i)).exists() for i in range(10)))
        for e in events:
            e.set()
            e.set()
        for f in futures:
            with pytest.raises(InterruptedError):
                f.result(1)
    assert json.loads(client.call_tool("echo", {"alive": 1}))["args"]["alive"] == 1
    wait_until(lambda: len((tmp_path / "notices").read_text().splitlines()) == 10)
    assert len(set((tmp_path / "notices").read_text().splitlines())) == 10


def test_exit_reconnect_environment_and_global_close(server):
    def info(cfg):
        return json.loads(bridge._stdio_client(cfg).call_tool("echo", {}))

    a = info(server)
    b = info(dict(server, env={"OPT": "変更"}))
    assert a["pid"] != b["pid"] and b["env"] == "変更"
    assert a == info(server)
    with pytest.raises(RuntimeError):
        bridge._stdio_client(server).call_tool("echo", {"exit": True})
    c = info(server)
    assert c["pid"] != a["pid"]
    bridge.close_mcp_clients()
    bridge.close_mcp_clients()
    for pid in [a["pid"], b["pid"], c["pid"]]:
        assert not psutil.pid_exists(pid)


def test_interpreter_exit_reaps_private_and_pooled_children(server):
    run = subprocess.run([sys.executable, "-c", """
import json,sys
from bandori_tools import mcp_bridge as m
cfg = json.loads(sys.argv[1])
clients = [m.StdioMcpClient(cfg), m._stdio_client(cfg)]
for c in clients:
    print(json.loads(c.call_tool("echo", {}))["pid"],flush=True)
""", json.dumps(server)], capture_output=True, check=True, timeout=10)
    pids = [int(i) for i in run.stdout.splitlines()]
    assert len(set(pids)) == 2
    wait_until(lambda: all(not psutil.pid_exists(i) for i in pids))


def test_child_exit_detected_when_descendant_keeps_stdout(server, tmp_path):
    with bridge.StdioMcpClient(server) as client:
        try:
            start = time.monotonic()
            with pytest.raises(RuntimeError):
                client.call_tool("echo", {"inherit": True})
            assert time.monotonic() - start < 3
            assert not client._handle.alive
            # The supervisor must retire the pipe owner without waiting for
            # the descendant's release flag. An external init process owns
            # reaping orphaned Unix zombies after they have terminated.
            pid = int((tmp_path / "inherited").read_text())

            def stopped():
                try:
                    return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
                except psutil.NoSuchProcess:
                    return True

            wait_until(stopped)
            assert not (tmp_path / "released").exists()
        finally:
            (tmp_path / "release").touch()


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not installed")
def test_node_stdio_and_literal_arguments(server, tmp_path):
    script = tmp_path / "Node 例.cjs"
    script.write_text("""
const rl = require('readline').createInterface({input: process.stdin});
rl.on('line', line => {
    const r = JSON.parse(line);
    if (r.id === undefined) return;
    const result = r.method === 'initialize' ? {} : {content:[{type:'text',text:process.argv[2]}]};
    console.log(JSON.stringify({jsonrpc:'2.0',id:r.id,result}));
});
""", encoding="utf-8")
    arg = "日本語 & $HOME | a b"
    with bridge.StdioMcpClient(dict(server, command="node", args=[str(script), arg])) as client:
        assert client.call_tool("echo", {}) == arg
