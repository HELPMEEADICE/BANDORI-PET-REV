"""Exercise the four compiled tools against temporary files and private queues."""
from contextlib import closing
import json
import os
import subprocess
import sys
import uuid

import pytest

from bandori_core import _pet_ipc as native
from bandori_core.ipc_bus import main_queue_paths
from bandori_tools.agent_cli import program


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    root = tmp_path / "测试 服务"
    root.mkdir()
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", f"agent-test-{uuid.uuid4().hex}")
    monkeypatch.setenv("BANDORI_PET_ROOT", str(root))
    monkeypatch.setenv("BANDORI_PET_DATA_DIR", str(root))
    (root / "config.json").write_text('{"language":"zh_CN"}', encoding="utf-8")
    yield root


def invoke(root, tool, *args, wire=b""):
    return subprocess.run([str(program(tool)), *args], cwd=root, input=wire,
                          capture_output=True, timeout=12,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


def read_events(router):
    router.sync()
    events = []
    for sender, line in router.drain():
        assert sender.startswith("oneshot-")
        topic, payload = line.split("\t", 1)
        assert topic == "AI_EVENT"
        events.append(json.loads(payload))
    return events


def test_event_and_mock_codex_share_private_overlay_but_never_echo_the_command(workspace):
    # The fake executable is the test interpreter reading a local file named
    # "exec". No external codex, MCP server, credentials or network are used.
    (workspace / "exec").write_text(
        "import json,sys\n"
        "assert sys.argv[1:] == ['--json', 'local-test-prompt']\n"
        "print(json.dumps({'type':'response.delta','delta':'测试'}),flush=True)\n"
        "print(json.dumps({'type':'item.started','item':{'type':'command_execution','command':'ls'}}),"
        "file=sys.stderr,flush=True)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    paths = main_queue_paths()
    with closing(native.NativeRouter(paths, "agent-test-owner", ["AI_EVENT"])) as router:
        event = {"state": "thinking", "text": "猫・猫🐈", "extra": [1]}
        result = invoke(workspace, "bandori-ai-event", "--raw-json", json.dumps(event))
        assert result.returncode == 0, result.stderr
        assert read_events(router) == [event]
        result = invoke(workspace, "bandori-codex-runner", f"--codex={sys.executable}",
                        "--source", "test", "--character=a", "--no-echo", "--", "local-test-prompt")
        assert result.returncode == 7, result.stderr
        assert not result.stdout
        events = read_events(router)
        assert [e["state"] for e in events] == ["thinking", "stream", "tool", "error"]
        assert all(e["source"] == "test" and e["character"] == "a" for e in events)
        assert events[1]["text"] == "测试" and events[1]["mode"] == "append"
        assert "local-test-prompt" not in str(events)
    assert not any(p.exists() for p in paths)


def test_native_servers_resynchronize_and_restrict_filesystem_access(workspace):
    request = {"id": 5, "method": "tools/call", "params": {"name": "bandori_health"}}
    body = json.dumps(request).encode()
    wire = b"bad\ncontent-length: %d\r\n\r\n" % len(body) + body
    result = invoke(workspace, "bandori-mcp-server", wire=wire)
    assert result.returncode == 0, result.stderr
    first, second = map(json.loads, result.stdout.splitlines())
    assert first["error"]["code"] == -32603
    assert second["id"] == 5 and not second["result"]["isError"]
    allowed = workspace / "allowed"
    allowed.mkdir()
    (allowed / "read.txt").write_text("allowed", encoding="utf-8")
    (workspace / "other.txt").write_text("forbidden-fixture", encoding="utf-8")
    wire = b""
    for index, path in enumerate([allowed / "read.txt", workspace / "other.txt"]):
        request["id"] = index
        request["params"] = {"name": "read_text_file", "arguments": {"path": str(path)}}
        wire += json.dumps(request).encode() + b"\n"
    result = invoke(workspace, "filesystem-mcp-server", str(allowed), wire=wire)
    assert result.returncode == 0, result.stderr
    ok, denied = map(json.loads, result.stdout.splitlines())
    assert not ok["result"]["isError"] and "allowed" in ok["result"]["content"][0]["text"]
    assert denied["result"]["isError"] and "forbidden-fixture" not in denied["result"]["content"][0]["text"]
