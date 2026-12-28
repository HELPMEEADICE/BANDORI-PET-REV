"""Check native loading rules against the compatibility path for old extensions."""
from unittest.mock import patch

import pytest

from bandori_core import config_manager as config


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
    if config._native_config is None:
        pytest.skip("Build the new config extension with python tools/build_config.py")
    actual = normalize(value)
    with patch.object(config, "_native_config", None):
        assert actual == normalize(value)
