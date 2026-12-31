import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bandori_tools import mcp_bridge


TOOLS = [
    {"name": "read_file", "inputSchema": {"type": "object"}},
    {"name": "write_file", "inputSchema": {"type": "object"}},
]


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", lambda *_args: copy.deepcopy(TOOLS))
    return {
        "llm_mcp_enabled": True,
        "llm_mcp_use_native": False,
        "llm_mcp_servers": [{
            "label": "files", "transport": "http", "url": "https://example.invalid/mcp",
            "enabled": True, "require_approval": "never", "allowed_tools": [],
        }],
    }


@pytest.fixture
def transport(monkeypatch):
    call = Mock(return_value="executed")
    monkeypatch.setattr(mcp_bridge, "_call_http_tool", call)
    return call


def discover(config):
    return {tool["function"]["name"] for tool in mcp_bridge.mcp_proxy_tools(config)}


@pytest.mark.parametrize("change", [
    lambda cfg: cfg.update(llm_mcp_enabled=False),
    lambda cfg: cfg.update(llm_mcp_servers=[]),
    lambda cfg: cfg["llm_mcp_servers"][0].update(enabled=False),
    lambda cfg: cfg["llm_mcp_servers"][0].update(require_approval="always"),
    lambda cfg: cfg["llm_mcp_servers"][0].update(allowed_tools=["read_file"]),
    lambda cfg: cfg["llm_mcp_servers"][0].update(url="https://changed.invalid/mcp"),
    lambda cfg: cfg["llm_mcp_servers"][0].update(env={"TOKEN": "changed"}),
])
def test_revoked_or_changed_mcp_permissions_block_cached_tool(config, transport, change):
    assert "mcp__files__write_file" in discover(config)
    change(config)

    result = mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    transport.assert_not_called()
    assert "executed" not in result


def test_disabled_discovery_discards_previous_bindings(config, transport):
    discover(config)
    config["llm_mcp_enabled"] = False
    assert discover(config) == set()
    config["llm_mcp_enabled"] = True

    mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    transport.assert_not_called()


def test_tool_omitted_by_current_allowlist_cannot_be_called(config, transport):
    discover(config)
    config["llm_mcp_servers"][0]["allowed_tools"] = ["read_file"]
    assert discover(config) == {"mcp__files__read_file"}

    mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)
    transport.assert_not_called()
    assert mcp_bridge.call_mcp_tool("mcp__files__read_file", {}, tool_config=config) == "executed"
    assert transport.call_args.args[1] == "read_file"


def test_requests_with_same_tool_names_keep_independent_server_bindings(config, transport):
    other = copy.deepcopy(config)
    other["llm_mcp_servers"][0]["url"] = "https://other.invalid/mcp"
    discover(config)
    discover(other)

    for current in (config, other, config):
        mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=current)

    assert [call.args[0]["url"] for call in transport.call_args_list] == [
        "https://example.invalid/mcp", "https://other.invalid/mcp", "https://example.invalid/mcp",
    ]


def test_fresh_request_cannot_borrow_another_requests_tools(config, transport):
    fresh = copy.deepcopy(config)
    discover(config)

    mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=fresh)

    transport.assert_not_called()


@pytest.mark.parametrize("approval", ["always", "", "auto", None])
def test_discovered_tools_require_explicit_execution_approval(config, transport, approval):
    config["llm_mcp_servers"][0]["require_approval"] = approval
    discover(config)

    result = mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    transport.assert_not_called()
    assert "blocked by approval" in result


def test_responses_proxy_tools_preserve_request_authorization(config, transport):
    tools = mcp_bridge.mcp_proxy_tools(config, exclude_native=True)
    assert any(tool["function"]["name"] == "mcp__files__write_file" for tool in tools)

    result = mcp_bridge.call_mcp_tool("mcp__files__write_file", {"text": "hello"}, tool_config=dict(config))

    assert result == "executed"
    transport.assert_called_once_with(config["llm_mcp_servers"][0], "write_file", {"text": "hello"}, cancel_event=None)


def test_approved_stdio_tool_still_dispatches(config, monkeypatch):
    config["llm_mcp_servers"][0].update(transport="stdio", command="fake-server")
    call = Mock(return_value="stdio executed")
    monkeypatch.setattr(mcp_bridge, "_stdio_client", lambda _server: SimpleNamespace(
        list_tools=lambda _cancel: TOOLS, call_tool=call,
    ))
    mcp_bridge.mcp_proxy_tools(config)

    result = mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    assert result == "stdio executed"
    call.assert_called_once_with("write_file", {}, cancel_event=None)


@pytest.mark.parametrize("scope", [None, [None], [1], ["read", False], {}, ", ", [" "]])
def test_malformed_scope_never_enables_all_connector_tools(config, scope, monkeypatch):
    config["llm_mcp_use_native"] = True
    config["llm_mcp_servers"][0]["allowed_tools"] = scope
    discovery = Mock(side_effect=AssertionError("unauthorized discovery"))
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", discovery)
    assert mcp_bridge.mcp_native_tools(config) == []
    assert mcp_bridge.mcp_proxy_tools(config) == []
    discovery.assert_not_called()


def test_companion_cannot_discover_or_delegate_a_connector(config, monkeypatch):
    config.update(llm_mcp_use_native=True, _remote_companion_request=True)
    discovery = Mock(side_effect=AssertionError("remote discovery"))
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", discovery)
    assert mcp_bridge.mcp_native_tools(config) == []
    assert mcp_bridge.mcp_proxy_tools(config) == []
    discovery.assert_not_called()


@pytest.mark.parametrize("url", [
    "file:///temporary/file", "https://name:secret@example.invalid/api",
    "http://example.invalid/\nother", "http://example.invalid/#token", {}, None,
])
def test_native_delegation_rejects_invalid_or_credential_bearing_urls(config, url):
    config["llm_mcp_use_native"] = True
    config["llm_mcp_servers"][0].update(transport="native", url=url)
    assert mcp_bridge.mcp_native_tools(config) == []


def test_native_only_tool_cannot_be_invoked_through_proxy(config, transport):
    config["llm_mcp_use_native"] = True
    tools = mcp_bridge.mcp_native_tools(config)
    assert not mcp_bridge.mcp_proxy_tools(config, exclude_native=True)
    assert any(tool.get("type") == "mcp" for tool in tools)

    mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    transport.assert_not_called()


def test_discovery_failure_returns_a_request_local_status_tool(config, transport, monkeypatch):
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", Mock(side_effect=RuntimeError("offline")))
    assert discover(config) == {"mcp__files__status"}

    result = mcp_bridge.call_mcp_tool("mcp__files__status", {}, tool_config=config)

    assert "offline" in result
    transport.assert_not_called()


def test_cancelled_discovery_does_not_authorize_partially_discovered_tools(config, transport, monkeypatch):
    config["llm_mcp_servers"].append({**config["llm_mcp_servers"][0], "label": "second"})
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", Mock(side_effect=[TOOLS, InterruptedError()]))
    assert discover(config) == set()

    mcp_bridge.call_mcp_tool("mcp__files__write_file", {}, tool_config=config)

    transport.assert_not_called()


def test_plugin_cannot_shadow_mcp_or_its_approval(config, transport):
    name = "mcp__files__write_file"
    runner = Mock(return_value="wrong")
    config.update(_plugin_tools=[{"id": "other", "spec": {"name": name}}], _plugin_tool_runner=runner)
    config["llm_mcp_servers"][0]["require_approval"] = "always"
    assert name in discover(config)
    assert "blocked by approval" in mcp_bridge.call_mcp_tool(name, {}, tool_config=config)
    runner.assert_not_called()
    transport.assert_not_called()


def test_ambiguous_sanitized_name_is_never_bound(config, transport, monkeypatch):
    monkeypatch.setattr(mcp_bridge, "_list_http_tools", lambda *_: [{"name": "a b"}, {"name": "a+b"}])
    assert "mcp__files__a_b" not in discover(config)
    mcp_bridge.call_mcp_tool("mcp__files__a_b", {}, tool_config=config)
    transport.assert_not_called()
