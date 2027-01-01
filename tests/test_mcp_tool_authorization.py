"""Settings probe boundaries. Chat authorization lives in chat-services::tests::tools."""
from unittest.mock import Mock

import pytest

from bandori_tools import mcp_bridge


@pytest.fixture
def discovery(monkeypatch):
    request = Mock(return_value=[{"name": "read_file"}, {"name": "write_file"}])
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", request)
    return request


def probe(**server):
    return mcp_bridge.test_mcp_servers({
        "llm_mcp_enabled": True,
        "llm_mcp_servers": [{"transport": "http", "label": "files", **server}],
    })


@pytest.mark.parametrize("scope", [None, [None], [1], ["read", False], {}, ", ", [" "]])
def test_malformed_scope_never_enables_discovery(discovery, scope):
    _, message = probe(allowed_tools=scope)
    discovery.assert_not_called()
    assert "write_file" not in message


@pytest.mark.parametrize("enabled", [False, "true", 1])
def test_disabled_server_is_not_contacted(discovery, enabled):
    assert not probe(enabled=enabled)[0]
    discovery.assert_not_called()


def test_probe_reports_only_allowed_tools(discovery):
    ok, message = probe(allowed_tools=["read_file"])
    discovery.assert_called_once()
    assert ok and "read_file" in message and "write_file" not in message
