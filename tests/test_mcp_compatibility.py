"""Public contracts exercised against real, side-effect-free local servers."""
import sys
from pathlib import Path

import pytest

from bandori_tools import local_tools, mcp_bridge as bridge

ROOT = Path(__file__).resolve().parents[1]


def test_bundled_filesystem_proxy(tmp_path):
    root = tmp_path / "猫 フォルダ"
    root.mkdir()
    (root / "例.txt").write_text("你好、日本語 🐈", encoding="utf-8")
    server = dict(label="my files", command=sys.executable, transport="stdio",
                  args=[str(ROOT / "filesystem_mcp_server.py"), str(root)], cwd=str(root),
                  allowed_tools="read_text_file", require_approval="never")
    config = dict(llm_mcp_enabled=True, llm_mcp_servers=[server])
    try:
        tools = bridge.mcp_proxy_tools(config)
        name = "mcp__my_files__read_text_file"
        assert [t["function"]["name"] for t in tools] == [name]
        assert tools[0]["function"]["parameters"]["required"] == ["path"]
        assert "你好、日本語 🐈" in local_tools.run_local_tool_call(name, {"path": "例.txt"}, config)["content"]
        assert "outside allowed roots" in bridge.call_mcp_tool(name, {"path": ".."}, tool_config=config)
        server["require_approval"] = "always"
        assert "no longer approved" in bridge.call_mcp_tool(name, {}, tool_config=config)
    finally:
        bridge.close_mcp_clients()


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
    assert bridge.mcp_proxy_tools(config) == []
    assert bridge.mcp_native_tools(config) == [
        dict(type="mcp", server_label="a", connector_id="stub", require_approval="never", allowed_tools=["a", "b"])
    ]
