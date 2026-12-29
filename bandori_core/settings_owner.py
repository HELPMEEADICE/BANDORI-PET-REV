"""Commit an owner settings command and update the running pet only after persistence."""
from bandori_core.config_manager import DEFAULTS
from bandori_core.process_utils import clamp_int
from bandori_core.proactive_care_policy import editable_care_policy, RUNTIME_FIELDS
from bandori_core.settings_bus import commit_settings_patch
from bandori_live2d.live2d_quality import clamp_moc3_visible_height
from bandori_platform.screen_awareness_config import SCREEN_RECEIVER_KEYS


_SETTINGS_MAP = (
    ("fps", "fps", 120),
    ("show_fps", "show_fps", False),
    ("opacity", "opacity", 1.0),
    ("dark_theme", "dark", False),
    ("vsync", "vsync", True),
    ("gpu_acceleration", "gpu_acceleration", True),
    ("music_bounce_enabled", "music_bounce_enabled", False),
    ("game_topmost", "game_topmost", False),
    ("obs_window_capture_compatible", "obs_window_capture_compatible", False),
    ("chat_window_normal_window", "chat_window_normal_window", False),
    ("chat_attachment_auto_cleanup_enabled", "chat_attachment_auto_cleanup_enabled", False),
    ("chat_attachment_retention_days", "chat_attachment_retention_days", 30),
    ("hide_live2d_model", "hide_live2d_model", False),
    ("live2d_idle_actions_enabled", "live2d_idle_actions_enabled", True),
    ("live2d_random_actions_enabled", "live2d_random_actions_enabled", True),
    ("live2d_head_tracking_enabled", "live2d_head_tracking_enabled", True),
    ("live2d_mutual_gaze_enabled", "live2d_mutual_gaze_enabled", False),
    ("move_all_roles_together", "move_all_roles_together", False),
    ("poke_motion", "poke_motion", ""),
    ("poke_expression", "poke_expression", ""),
    ("birthday_tray_notifications_enabled", "birthday_tray_notifications_enabled", True),
    ("live2d_quality", "live2d_quality", "balanced"),
    # Model zoom defaults to 100%; the native layout applies screen DPI.
    ("live2d_scale", "live2d_scale", DEFAULTS["live2d_scale"]),
    ("moc3_leg_crop_enabled", "moc3_leg_crop_enabled", DEFAULTS["moc3_leg_crop_enabled"]),
    ("moc3_visible_height", "moc3_visible_height", DEFAULTS["moc3_visible_height"]),
    ("compact_ai_window_enabled", "compact_ai_window_enabled", False),
    ("compact_ai_window_opacity", "compact_ai_window_opacity", 44),
    ("compact_ai_window_font_size", "compact_ai_window_font_size", 12),
    ("compact_ai_window_background_color", "compact_ai_window_background_color", ""),
    ("compact_ai_window_text_color", "compact_ai_window_text_color", "#24242a"),
    ("compact_ai_window_auto_hide", "compact_ai_window_auto_hide", False),
    ("compact_ai_window_auto_hide_seconds", "compact_ai_window_auto_hide_seconds", 8),
    ("compact_ai_window_show_on_hover", "compact_ai_window_show_on_hover", True),
    ("ai_event_overlay_enabled", "ai_event_overlay_enabled", False),
    ("ai_status_port_enabled", "ai_status_port_enabled", False),
    ("ai_status_port", "ai_status_port", 38472),
    ("ai_status_token", "ai_status_token", ""),
    ("chat_integration_enabled", "chat_integration_enabled", False),
    ("chat_integration_overlay_enabled", "chat_integration_overlay_enabled", True),
    ("chat_integration_include_context", "chat_integration_include_context", True),
    ("chat_integration_port", "chat_integration_port", 38473),
    ("chat_integration_token", "chat_integration_token", ""),
    ("napcat_enabled", "napcat_enabled", False),
    ("napcat_ws_url", "napcat_ws_url", "ws://127.0.0.1:3001"),
    ("napcat_access_token", "napcat_access_token", ""),
    ("napcat_auto_reply_enabled", "napcat_auto_reply_enabled", False),
    ("napcat_reply_private", "napcat_reply_private", True),
    ("napcat_reply_group_at_only", "napcat_reply_group_at_only", True),
    ("napcat_reply_mention_sender", "napcat_reply_mention_sender", True),
    ("napcat_reply_character", "napcat_reply_character", ""),
    ("napcat_save_policy", "napcat_save_policy", "all"),
    ("napcat_group_retention_mode", "napcat_group_retention_mode", "manual"),
    ("napcat_group_retention_days", "napcat_group_retention_days", 7),
    ("napcat_private_retention_mode", "napcat_private_retention_mode", "manual"),
    ("napcat_private_retention_days", "napcat_private_retention_days", 30),
    ("screen_awareness_enabled", "screen_awareness_enabled", False),
    ("screen_awareness_interval_minutes", "screen_awareness_interval_minutes", 30),
    ("screen_awareness_character_mode", "screen_awareness_character_mode", "random_visible"),
    ("screen_awareness_character", "screen_awareness_character", ""),
    ("screen_awareness_max_screenshot_width", "screen_awareness_max_screenshot_width", 1920),
    ("screen_awareness_model_mode", "screen_awareness_model_mode", "main"),
    ("screen_awareness_display_mode", "screen_awareness_display_mode", "floating"),
    ("screen_awareness_include_process_name", "screen_awareness_include_process_name", True),
    ("screen_awareness_include_window_title", "screen_awareness_include_window_title", False),
)


def _models_runtime_signature(models) -> tuple:
    if not isinstance(models, list):
        return ()
    signature = []
    for item in models:
        if not isinstance(item, dict):
            continue
        signature.append((
            str(item.get("character", "") or "").strip(),
            str(item.get("costume", "") or "").strip(),
            str(item.get("path", "") or "").strip(),
        ))
    return tuple(signature)


def apply_owner_settings(cfg, data, pet_window_ref, *, active, relaunch, importing=False):
    language = data.get("language")
    selected_char = str(data.get("character", "") or "").strip()
    selected_costume = str(data.get("costume", "") or "").strip()
    selected_model_changed = bool(selected_char and selected_costume) and (
        selected_char != pet_window_ref.get("char")
        or selected_costume != pet_window_ref.get("costume")
    )
    needs_relaunch = active() and (
        selected_model_changed
        or ("models" in data and _models_runtime_signature(data["models"]) != _models_runtime_signature(cfg.get("models")))
        or ("vsync" in data and bool(data["vsync"]) != bool(cfg.get("vsync", True)))
    )
    patch, refs = (dict(data) if importing else {}), {}
    if "revue_theme" in data:
        if importing or not isinstance(data["revue_theme"], bool):
            return False
        patch["revue_theme"] = data["revue_theme"]
    for cfg_key, ref_key, default in _SETTINGS_MAP:
        if cfg_key not in data:
            continue
        value = data[cfg_key]
        if cfg_key in ("ai_status_port", "chat_integration_port"):
            value = clamp_int(value, 1024, 65535, default)
        elif cfg_key == "compact_ai_window_auto_hide_seconds":
            value = clamp_int(value, 1, 600, default)
        elif cfg_key == "moc3_leg_crop_enabled":
            value = bool(value)
        elif cfg_key == "moc3_visible_height":
            value = clamp_moc3_visible_height(value, default)
        patch[cfg_key] = value
        refs[ref_key] = value
    if language:
        patch["language"] = refs["language"] = language
    for key in (
        *SCREEN_RECEIVER_KEYS,
        "user_name",
        "user_avatar_color",
        "user_avatar_path",
        "user_profiles",
        "active_user_profile",
        "pov_mode",
        "pov_custom_prompt",
        "pov_custom_personas",
        "pov_role_character",
        "character_persona_presets",
        "character_persona_active",
        "model_action_settings",
        "models",
        "alarms",
        "pomodoros",
        "proactive_companion",
        "proactive_care_policy",
        "reminder_display_mode",
    ):
        if key in data and (data[key] is not None or key in SCREEN_RECEIVER_KEYS):
            value = data[key]
            if key == "proactive_care_policy":
                policy = cfg.get(key, {})
                value = {**editable_care_policy({**policy, **value}),
                         **{k: policy.get(k, "") for k in RUNTIME_FIELDS}}
            patch[key] = value
    if selected_char and selected_costume:
        patch.update(character=selected_char, costume=selected_costume)
        refs.update(char=selected_char, costume=selected_costume)
    if importing:
        # Package validation pulls in the native updater. Ordinary settings
        # and the first pet launch have no dependency on that extension.
        from bandori_core.data_package import commit_import_patch as commit
    else:
        commit = commit_settings_patch
    if not commit(cfg, patch):
        return False
    data.update(patch)
    pet_window_ref.update(refs)
    if needs_relaunch:
        pet_window_ref["suppress_next_model_relaunch"] = (selected_char, selected_costume)
        relaunch(persist_config=False)
    return True
