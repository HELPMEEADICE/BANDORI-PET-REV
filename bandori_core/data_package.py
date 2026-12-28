"""Settings bundle schema shared by the data page and the main configuration writer."""

import json
import os

from bandori_core import _pet_config as _bundle, _pet_update
from bandori_core.config_manager import BUILTIN_LLM_API_PROFILES, DEFAULTS, normalized_llm_profiles


DATA_PACKAGE_FORMAT = "bandori_pet_settings_bundle"
DATA_PACKAGE_VERSION = 1

DATA_CATEGORY_ALL = "all"
DATA_CATEGORY_LIVE2D = "live2d_models"
DATA_CATEGORY_LLM = "llm"
DATA_CATEGORY_TTS = "tts"
DATA_CATEGORY_ASR = "asr"
DATA_CATEGORY_POV = "pov"
DATA_CATEGORY_CHARACTER_PERSONA = "character_persona"
DATA_CATEGORY_RELATIONSHIP = "relationship"
DATA_CATEGORY_REMINDERS = "reminders"
DATA_CATEGORY_SCREEN_AWARENESS = "screen_awareness"
DATA_CATEGORY_COMPACT = "compact_window"
DATA_CATEGORY_CHAT = "chat_integration"
DATA_CATEGORY_MCP = "mcp_computer"
DATA_CATEGORY_MISC = "misc"
DATA_CATEGORY_CLICK_PROFILES = "click_motion_profiles"

BUILTIN_LLM_API_PROFILE_NAMES = {
    str(profile.get("name", "")).strip()
    for profile in BUILTIN_LLM_API_PROFILES
}

SECRET_CONFIG_KEYS = set(_bundle.PACKAGE_SECRET_KEYS)

DATA_CONFIG_KEYS = {
    DATA_CATEGORY_LIVE2D: (
        "character",
        "costume",
        "models",
        "model_action_settings",
        "live2d_idle_actions_enabled",
        "live2d_random_actions_enabled",
        "live2d_head_tracking_enabled",
        "live2d_mutual_gaze_enabled",
        "birthday_tray_notifications_enabled",
    ),
    DATA_CATEGORY_LLM: (
        "llm_api_url",
        "llm_model_id",
        "llm_aux_api_url",
        "llm_aux_model_id",
        "llm_aux_enable_thinking",
        "llm_aux_vision_fallback_enabled",
        "llm_api_mode",
        "llm_web_search_enabled",
        "llm_web_search_engine",
        "llm_web_search_show_sources",
        "llm_chat_history_message_limit",
        "llm_compact_history_message_limit",
        "llm_cross_chat_history_enabled",
        "llm_custom_system_prompt_enabled",
        "llm_custom_system_prompt",
        "llm_api_profiles",
        "llm_active_api_profile",
        "user_name",
        "user_avatar_color",
        "user_avatar_path",
        "user_profiles",
        "active_user_profile",
        "chat_avatar_paths",
        "group_chat_sidebar_ratio",
        "group_chat_sidebar_collapsed",
        "chat_window_always_on_top",
        "llm_enable_thinking",
        "llm_show_reasoning",
    ),
    DATA_CATEGORY_TTS: (
        "tts_enabled",
        "tts_preset",
        "tts_qwen_settings",
        "tts_api_url",
        "tts_language",
        "tts_reference_character",
        "tts_streaming",
        "tts_temperature",
        "tts_translate_to_selected_language",
        "tts_use_reference_text",
    ),
    DATA_CATEGORY_ASR: (
        "asr_enabled",
        "asr_device",
        "asr_microphone",
        "asr_language",
        "asr_streaming",
        "asr_auto_send",
        "asr_insert_mode",
        "asr_max_record_seconds",
    ),
    DATA_CATEGORY_POV: (
        "pov_mode",
        "pov_custom_prompt",
        "pov_custom_personas",
        "pov_role_character",
        "user_profiles",
        "active_user_profile",
    ),
    DATA_CATEGORY_CHARACTER_PERSONA: (
        "character_persona_presets",
        "character_persona_active",
    ),
    DATA_CATEGORY_REMINDERS: (
        "alarms",
        "pomodoros",
        "proactive_companion",
        "proactive_care_policy",
        "reminder_display_mode",
    ),
    DATA_CATEGORY_SCREEN_AWARENESS: (
        "screen_awareness_enabled",
        "screen_awareness_interval_minutes",
        "screen_awareness_character_mode",
        "screen_awareness_character",
        "screen_awareness_max_screenshot_width",
        "screen_awareness_model_mode",
        "screen_awareness_display_mode",
        "screen_awareness_include_process_name",
        "screen_awareness_include_window_title",
    ),
    DATA_CATEGORY_COMPACT: (
        "compact_ai_window_enabled",
        "compact_ai_window_auto_hide",
        "compact_ai_window_auto_hide_seconds",
        "compact_ai_window_show_on_hover",
        "compact_ai_window_background_color",
        "compact_ai_window_text_color",
        "compact_ai_window_opacity",
        "compact_ai_window_font_size",
        "ai_event_overlay_enabled",
        "ai_status_port_enabled",
        "ai_status_port",
        "ai_status_token",
    ),
    DATA_CATEGORY_CHAT: (
        "chat_integration_enabled",
        "chat_integration_overlay_enabled",
        "chat_integration_include_context",
        "chat_integration_port",
        "chat_integration_token",
        "napcat_enabled",
        "napcat_ws_url",
        "napcat_access_token",
        "napcat_auto_reply_enabled",
        "napcat_reply_private",
        "napcat_reply_group_at_only",
        "napcat_reply_mention_sender",
        "napcat_reply_character",
        "napcat_save_policy",
        "napcat_group_retention_mode",
        "napcat_group_retention_days",
        "napcat_private_retention_mode",
        "napcat_private_retention_days",
    ),
    DATA_CATEGORY_MCP: (
        "llm_hide_tool_call_details",
        "llm_mcp_enabled",
        "llm_mcp_use_native",
        "llm_mcp_servers",
        "computer_use_enabled",
        "computer_use_auto_detect",
        "computer_use_send_screenshots",
        "computer_use_max_screenshot_width",
        "computer_use_allow_screenshot",
        "computer_use_allow_mouse",
        "computer_use_allow_keyboard",
        "computer_use_allow_clipboard",
        "computer_use_allow_wait",
    ),
    DATA_CATEGORY_MISC: (
        "language",
        "fps",
        "show_fps",
        "opacity",
        "dark_theme",
        "vsync",
        "gpu_acceleration",
        "music_bounce_enabled",
        "game_topmost",
        "obs_window_capture_compatible",
        "chat_window_normal_window",
        "chat_attachment_auto_cleanup_enabled",
        "chat_attachment_retention_days",
        "hide_live2d_model",
        "auto_start",
        "drag_locked",
        "live2d_quality",
        "live2d_scale",
        "moc_legacy_framing_enabled",
        "moc3_leg_crop_enabled",
        "moc3_visible_height",
        "chat_display_names",
        "pinned_chat_keys",
        "live2d_hit_alpha_threshold",
        "live2d_lip_sync_max_open",
        "window_x",
        "window_y",
        "window_width",
        "window_height",
        "pixel_window_x",
        "pixel_window_y",
        "pet_mode",
    ),
    DATA_CATEGORY_CLICK_PROFILES: (
        "click_motion_profiles",
    ),
}

DATA_EXPORT_ORDER = (
    DATA_CATEGORY_LIVE2D,
    DATA_CATEGORY_CLICK_PROFILES,
    DATA_CATEGORY_LLM,
    DATA_CATEGORY_TTS,
    DATA_CATEGORY_ASR,
    DATA_CATEGORY_POV,
    DATA_CATEGORY_CHARACTER_PERSONA,
    DATA_CATEGORY_RELATIONSHIP,
    DATA_CATEGORY_REMINDERS,
    DATA_CATEGORY_SCREEN_AWARENESS,
    DATA_CATEGORY_COMPACT,
    DATA_CATEGORY_CHAT,
    DATA_CATEGORY_MCP,
    DATA_CATEGORY_MISC,
)

IMPORT_CONFIG_KEYS = frozenset(key for keys in DATA_CONFIG_KEYS.values() for key in keys) - SECRET_CONFIG_KEYS


def public_profiles(profiles):
    return _bundle.public_profiles(profiles, BUILTIN_LLM_API_PROFILE_NAMES, None)


_I64_MAX = (1 << 63) - 1
_U64_MAX = (1 << 64) - 1


def validate_relationship_numbers(data):
    # The DB bridge extracts every integer (even nested row metadata) as i64.
    _pet_update.validate_numbers(data, DATA_CATEGORY_RELATIONSHIP, _I64_MAX)


def save_data_package(path, payload):
    """Only replace the previous export after encoding and flushing the entire bundle."""
    content = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
    path = os.path.abspath(path)
    return _pet_update.save_package(path, content)


def import_fields(values, keys):
    patch = _bundle.import_fields(values, keys, DEFAULTS, BUILTIN_LLM_API_PROFILE_NAMES)
    for field, value in patch.items():
        _pet_update.validate_numbers(value, field, _U64_MAX)
    return patch


def _merge_import_profiles(current, imported):
    return _bundle.merge_import_profiles(normalized_llm_profiles(current), imported)


def commit_import_patch(cfg, patch):
    from bandori_core.settings_bus import commit_settings_patch

    options = {"merge_profiles": _merge_import_profiles} if "llm_api_profiles" in patch else {}
    return commit_settings_patch(cfg, patch, **options)


def package_sections(payload, selected_category):
    return _bundle.package_sections(
        payload, selected_category, DATA_EXPORT_ORDER, DATA_PACKAGE_FORMAT, DATA_PACKAGE_VERSION
    )
