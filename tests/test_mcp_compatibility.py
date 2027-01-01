"""Public contracts exercised against real, side-effect-free local servers."""
import shutil
import sys
from pathlib import Path

import pytest

from bandori_tools import agent_cli, mcp_bridge as bridge

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_stdio_config_uses_bundled_server_without_python(tmp_path, monkeypatch):
    source = agent_cli.program("filesystem-mcp-server")
    installation = tmp_path / "宠物 安装目录"
    installation.mkdir()
    installed = installation / source.name
    shutil.copy2(source, installed)
    data = tmp_path / "授权目录"
    data.mkdir()
    (data / "例.txt").write_text("你好 🐈", encoding="utf-8")
    monkeypatch.setattr(agent_cli, "ROOT", installation)
    monkeypatch.setattr(bridge, "_APP_DIR", installation)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PATH", "")
    server = dict(command="python", args=["filesystem_mcp_server.py", str(data)], cwd="")
    assert bridge._validated_stdio_command(server) == (str(installed), [str(data)], str(installation))
    with bridge.StdioMcpClient(server) as client:
        assert "read_text_file" in [t["name"] for t in client.list_tools()]
        assert "你好 🐈" in client.call_tool("read_text_file", {"path": "例.txt"})
        assert "outside allowed roots" in client.call_tool("read_text_file", {"path": ".."})
    installed.unlink()
    with pytest.raises(FileNotFoundError, match="Missing installed component"):
        bridge._validated_stdio_command(server)
    for other in [
        {**server, "cwd": str(data)},
        {**server, "args": ["-u", *server["args"]]},
        {**server, "args": [str(data / server["args"][0])]},
    ]:
        assert bridge._validated_stdio_command(other)[:2] == ("python", other["args"])


def test_bundled_filesystem_server(tmp_path):
    root = tmp_path / "猫 フォルダ"
    root.mkdir()
    (root / "例.txt").write_text("你好、日本語 🐈", encoding="utf-8")
    server = dict(label="my files", command=sys.executable, transport="stdio",
                  args=[str(ROOT / "filesystem_mcp_server.py"), str(root)], cwd=str(root),
                  allowed_tools="read_text_file", require_approval="never")
    with bridge.StdioMcpClient(server) as client:
        tools = {item["name"]: item for item in client.list_tools()}
        assert tools["read_text_file"]["inputSchema"]["required"] == ["path"]
        assert "你好、日本語 🐈" in client.call_tool("read_text_file", {"path": "例.txt"})
        assert "outside allowed roots" in client.call_tool("read_text_file", {"path": ".."})


def test_bundled_pet_health(tmp_path):
    server = dict(command=sys.executable, args=[str(ROOT / "bandori_mcp_server.py")], cwd=str(tmp_path))
    with bridge.StdioMcpClient(server) as client:
        assert client.alive
        assert "bandori_health" in [t["name"] for t in client.list_tools()]
        assert client.call_tool("bandori_health", {}) == "BandoriPet MCP server is running."
        assert client.call_tool("unknown", {}).startswith("MCP tool returned an error: ")
    assert not client.alive
    client.close()


@pytest.mark.parametrize(("value", "expected"), [
    ({"content": [{"type": "image", "data": "ignored"}, {"type": "text", "text": "🌸"}],
      "structuredContent": {"猫": True}}, '[MCP image output omitted]\n🌸\n{"猫": true}'),
    ({"content": []}, '{"content": []}'),
    ({"isError": True, "content": [{"type": "text", "text": "bad"}]}, "MCP tool returned an error: bad"),
    ([1, 2], "[1, 2]"),
])
def test_result_text(value, expected):
    assert bridge._mcp_result_text(value) == expected


def test_provider_connector_is_never_local():
    config = dict(llm_mcp_enabled=True, llm_mcp_servers=[
        dict(transport="native", label="a", connector_id="stub", require_approval="never", allowed_tools="a, b"),
        dict(transport="native", label="b", connector_id="blocked", require_approval="always"),
    ])
    ok, message = bridge.test_mcp_servers(config)
    assert not ok
    assert message.count("connector_id") == 2
