"""Settings bundle schema shared by the data page and the main configuration writer."""

import json
import math
import os
import tempfile

from bandori_core.config_manager import BUILTIN_LLM_API_PROFILES, DEFAULTS, normalized_llm_profiles

try:
    from bandori_core import _pet_update
except ImportError:
    _pet_update = None


try:
    from bandori_core import _pet_config as _bundle
    if not hasattr(_bundle, "import_fields"):
        _bundle = None
except ImportError:
    _bundle = None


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

SECRET_CONFIG_KEYS = set(_bundle.PACKAGE_SECRET_KEYS) if _bundle else {
    "llm_api_key",
    "llm_aux_api_key",
    "asr_api_key",
    "ai_status_token",
    "chat_integration_token",
    "napcat_access_token",
}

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
        "asr_api_url",
        "asr_model_id",
        "asr_language",
        "asr_auto_send",
        "asr_insert_mode",
        "asr_sample_rate",
        "asr_max_record_seconds",
        "asr_timeout_seconds",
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
        "fluent_chat_window_enabled",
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
    if _bundle:
        return _bundle.public_profiles(profiles, BUILTIN_LLM_API_PROFILE_NAMES, None)
    result = []
    for profile in profiles if isinstance(profiles, list) else ():
        if not isinstance(profile, dict):
            continue
        name = str(profile.get("name", "")).strip()
        if name and name not in BUILTIN_LLM_API_PROFILE_NAMES:
            result.append({**{k: v for k, v in profile.items() if k not in SECRET_CONFIG_KEYS}, "name": name})
    return result


def _typed_value(key, value):
    default = DEFAULTS.get(key)
    if key == "dark_theme" and isinstance(value, bool):
        return value  # Also accepts the follow_system string.
    if key in ("llm_enable_thinking", "llm_aux_enable_thinking"):
        if value is None or isinstance(value, bool):
            return value
        raise ValueError(key)
    if isinstance(default, (str, bool, list, dict)) and not isinstance(value, type(default)):
        raise ValueError(key)
    if type(default) in (int, float):
        try:
            if isinstance(value, bool):
                raise ValueError(key)
            if isinstance(value, int):
                return value  # Preserve the JSON integer for the exact range check below.
            value = type(default)(value)
            if not math.isfinite(value):
                raise ValueError(key)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(key) from exc
    return value


_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_U64_MAX = (1 << 64) - 1


def _validate_import_numbers(value, field, max_integer):
    if _pet_update is not None:
        return _pet_update.validate_numbers(value, field, max_integer)
    if isinstance(value, int):
        if not _I64_MIN <= value <= max_integer:
            raise ValueError(field)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(field)
    elif isinstance(value, (dict, list, tuple)):
        for child in value.values() if isinstance(value, dict) else value:
            _validate_import_numbers(child, field, max_integer)


def validate_relationship_numbers(data):
    # The DB bridge extracts every integer (even nested row metadata) as i64.
    _validate_import_numbers(data, DATA_CATEGORY_RELATIONSHIP, _I64_MAX)


def save_data_package(path, payload):
    """Only replace the previous export after encoding and flushing the entire bundle."""
    content = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
    path = os.path.abspath(path)
    if _pet_update is not None:
        return _pet_update.save_package(path, content)
    temp = tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False)
    try:
        with temp:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        if os.path.exists(temp.name):
            os.unlink(temp.name)


def import_fields(values, keys):
    if _bundle:
        patch = _bundle.import_fields(values, keys, DEFAULTS, BUILTIN_LLM_API_PROFILE_NAMES)
        for field, value in patch.items():
            _validate_import_numbers(value, field, _U64_MAX)
        return patch
    patch = {k: _typed_value(k, values[k]) for k in keys if k in values and k not in SECRET_CONFIG_KEYS}
    if "llm_api_profiles" in patch:
        raw = patch.pop("llm_api_profiles")
        for profile in raw:
            if not isinstance(profile, dict) or not isinstance(profile.get("name"), str):
                raise ValueError("llm_api_profiles.name")
        profiles = public_profiles(raw)
        for profile in profiles:
            for k in profile.keys() & DEFAULTS.keys():
                profile[k] = _typed_value(k, profile[k])
        if profiles:
            patch["llm_api_profiles"] = profiles
    if str(patch.get("llm_active_api_profile", "")).strip() in BUILTIN_LLM_API_PROFILE_NAMES:
        patch["llm_active_api_profile"] = ""
    for field, value in patch.items():
        _validate_import_numbers(value, field, _U64_MAX)  # serde_json::Number: i64 or u64
    return patch


def _merge_import_profiles(current, imported):
    if _bundle:
        return _bundle.merge_import_profiles(normalized_llm_profiles(current), imported)
    previous = {p["name"]: p for p in normalized_llm_profiles(current)}
    merged = []
    for profile in imported:
        old = previous.pop(profile["name"], {})
        merged.append({**profile, **{k: old[k] for k in SECRET_CONFIG_KEYS if old.get(k)}})
    return [*previous.values(), *merged]


def commit_import_patch(cfg, patch):
    from bandori_core.settings_bus import commit_settings_patch

    options = {"merge_profiles": _merge_import_profiles} if "llm_api_profiles" in patch else {}
    return commit_settings_patch(cfg, patch, **options)


def package_sections(payload, selected_category):
    if _bundle:
        return _bundle.package_sections(
            payload, selected_category, DATA_EXPORT_ORDER, DATA_PACKAGE_FORMAT, DATA_PACKAGE_VERSION
        )
    if not isinstance(payload, dict):
        raise ValueError("settings package must be a JSON object")
    if payload.get("format") != DATA_PACKAGE_FORMAT:
        raise ValueError("unsupported settings package format")
    version = payload.get("version", DATA_PACKAGE_VERSION)
    if type(version) is not int or version != DATA_PACKAGE_VERSION:
        raise ValueError("unsupported settings package version")
    if selected_category != DATA_CATEGORY_ALL and selected_category not in DATA_EXPORT_ORDER:
        return {}
    sections = payload.get("sections", {})
    if not isinstance(sections, dict):
        raise ValueError("settings package sections must be a JSON object")
    if selected_category == DATA_CATEGORY_ALL:
        return {
            key: value
            for key, value in sections.items()
            if key in DATA_EXPORT_ORDER and isinstance(value, dict)
        }
    section = sections.get(selected_category)
    return {selected_category: section} if isinstance(section, dict) else {}
