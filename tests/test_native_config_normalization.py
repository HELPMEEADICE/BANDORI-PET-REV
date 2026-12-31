"""Regression coverage for configuration normalization through PyO3."""

import pytest

from bandori_core import config_manager as config


@pytest.mark.parametrize("patch", [
    {"enabled": "false"}, {"transport": "unsupported"},
    *({"allowed_tools": value} for value in (None, False, 1, {}, [None], [1, "read"], [" "], ", ,")),
])
def test_malformed_mcp_permissions_cannot_grant_all_after_roundtrip(patch):
    manager = config.ConfigManager.__new__(config.ConfigManager)
    manager._data = {"llm_mcp_servers": [
        {"label": "test", "command": "example", "require_approval": "never", **patch},
        {"label": "valid", "transport": "HTTP", "allowed_tools": "read, write", "require_approval": "never"},
    ]}
    for _ in range(2):
        manager._normalize_mcp_servers()
        invalid, valid = manager._data["llm_mcp_servers"]
        assert invalid["enabled"] is False and invalid["require_approval"] == "always"
        assert valid["enabled"] is True and valid["require_approval"] == "never"
        assert valid["allowed_tools"] == ["read", "write"]


def normalize(value):
    manager = config.ConfigManager.__new__(config.ConfigManager)
    manager._data = {
        "screen_awareness_enabled": value,
        "screen_awareness_display_mode": value,
        "screen_awareness_interval_minutes": value,
        "screen_awareness_character": value,
        "screen_awareness_character_mode": value,
        "screen_awareness_model_mode": value,
        "screen_awareness_include_process_name": value,
        "screen_awareness_max_screenshot_width": value,
        "screen_awareness_vision_api_key": "legacy",
        "llm_mcp_servers": [
            None,
            {"server_label": " a ", "transport": value, "args": value, "allowed_tools": value,
             "timeout_seconds": value, "env": {"key": value}, "require_approval": value,
             "headers": {"X-Opt": value}, "max_concurrency": value},
            {"label": "a"}, {"label": " b ", "args": "one  two", "allowed_tools": "a, b"},
        ],
    }
    manager._normalize_mcp_servers()
    manager._normalize_screen_awareness_settings()
    return (
        manager._data,
        config._normalize_user_profile({"name": value, "id": "__role__:愛\t\n音", "avatar_color": value}),
        config._normalize_llm_api_profile({
            "name": " test ", "llm_aux_enable_thinking": value, "llm_api_mode": value,
            "llm_web_search_engine": value, "llm_api_url": value,
            "llm_chat_history_message_limit": value, "llm_auto_continue_max_turns": value,
        }),
        config.normalize_model_action_profile({
            "default_motion": value,
            "click_motion_actions": {"head": value, "unknown": "no", "lower_body_left": {"expression": value}},
        }),
        config.normalized_llm_profiles(config.BUILTIN_LLM_API_PROFILES),
    )


@pytest.mark.parametrize("value", [
    None, False, True, 0, -3, 10**80, float("inf"), float("nan"), 1.9, "0", "  AUX ",
    "\ud800", "responses", "HTTP", "never", "system", "fixed", "Google", [" A ", 2, False], {"motion": " jump "},
])
def test_native_normalization(value):
    data, user, llm, actions, profiles = normalize(value)
    assert data["screen_awareness_enabled"] is (value is True)
    assert 5 <= data["screen_awareness_interval_minutes"] <= 120
    assert "screen_awareness_vision_api_key" not in data
    first, second = data["llm_mcp_servers"]
    assert [first["label"], second["label"]] == ["a", "b"]
    assert first["transport"] == ("http" if value == "HTTP" else "stdio")
    assert second["args"] == ["one", "two"]
    assert second["allowed_tools"] == ["a", "b"]
    assert user["key"] == "role-愛 音"
    assert user["name"] == str(value or "").strip()
    assert llm["llm_api_url"] == str(value).strip()
    assert llm["llm_api_mode"] == ("responses" if value == "responses" else "chat_completions")
    assert llm["llm_aux_enable_thinking"] is (value if isinstance(value, bool) else None)
    assert actions.get("default_motion", "") == str(value).strip()
    assert "unknown" not in actions.get("click_motion_actions", {})
    assert profiles == config.normalized_llm_profiles(profiles)
