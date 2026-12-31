//! The plugin service surface is deliberately narrower than the settings API.
//! A grant to change presentation settings does not delegate user decisions
//! about credentials, network destinations, automation or OS permissions.
use crate::{Error, Result};
use serde_json::{json, Value};

fn protected() -> Error {
    Error::remote(
        "permission_denied",
        "Operation reserved for application settings",
    )
}

pub(crate) fn editable(key: &str) -> bool {
    // Keep this list positive. Newly introduced switches must be reviewed
    // before an existing config.write grant can change them.
    matches!(
        key,
        "theme"
            | "dark_theme"
            | "revue_theme"
            | "language"
            | "chat_window_always_on_top"
            | "chat_window_normal_window"
            | "chat_window_width"
            | "chat_window_height"
            | "chat_window_x"
            | "chat_window_y"
            | "compact_ai_window_auto_hide"
            | "compact_ai_window_auto_hide_seconds"
            | "compact_ai_window_background_color"
            | "compact_ai_window_font_size"
            | "compact_ai_window_opacity"
            | "compact_ai_window_show_on_hover"
            | "compact_ai_window_text_color"
            | "compact_ai_window_enabled"
            | "group_chat_sidebar_collapsed"
            | "group_chat_sidebar_ratio"
            | "drag_locked"
            | "emotion_behavior_enabled"
            | "fps"
            | "game_topmost"
            | "gpu_acceleration"
            | "hide_live2d_model"
            | "live2d_hit_alpha_threshold"
            | "live2d_idle_actions_enabled"
            | "live2d_lip_sync_max_open"
            | "live2d_mutual_gaze_enabled"
            | "live2d_quality"
            | "live2d_random_actions_enabled"
            | "live2d_scale"
            | "moc3_leg_crop_enabled"
            | "moc3_visible_height"
            | "moc_legacy_framing_enabled"
            | "move_all_roles_together"
            | "opacity"
            | "pet_mode"
            | "pixel_window_x"
            | "pixel_window_y"
            | "reminder_display_mode"
            | "show_fps"
            | "user_avatar_color"
            | "vsync"
            | "window_height"
            | "window_width"
            | "window_x"
            | "window_y"
    )
}

fn check_write(key: &str, value: &Value) -> Result<()> {
    if !editable(key)
        || value.is_array()
        || value.is_object()
        || value.as_str().is_some_and(|text| {
            text.len() > 512
                || text.contains("://")
                || text.chars().any(char::is_control)
                || (key == "language"
                    && !text
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_')))
        })
    {
        return Err(protected());
    }
    Ok(())
}

fn private(key: &str) -> bool {
    let name = key.to_ascii_lowercase().replace(['-', '_', '.', ' '], "");
    pet_plugin_core::is_sensitive_key(key)
        || matches!(
            name.as_str(),
            "key" | "env" | "args" | "command" | "host" | "port" | "proxy"
        )
        || [
            "apikey",
            "accesstoken",
            "auth",
            "cookie",
            "passphrase",
            "password",
            "headers",
            "privatekey",
            "accesskey",
            "secret",
            "credential",
            "pairing",
            "permission",
            "granted",
            "endpoint",
            "url",
            "uri",
            "prompt",
            "persona",
        ]
        .iter()
        .any(|word| name.contains(word))
        || [
            "allow",
            "activeuserprofile",
            "aistatus",
            "alarm",
            "asr",
            "autostart",
            "chatintegration",
            "companion",
            "computeruse",
            "globalhotkeys",
            "llmmcp",
            "llmweb",
            "mcpserver",
            "napcat",
            "proactive",
            "pomodoro",
            "screenawareness",
            "tts",
            "userprofile",
            "waylandhyprland",
            "plugin",
        ]
        .iter()
        .any(|prefix| name.starts_with(prefix))
}

fn marker() -> Value {
    json!({"__bandoripet_secret_value__":true})
}

fn redact(value: &mut Value) {
    match value {
        Value::Object(map)
            if map.get("__bandoripet_secret_value__") == Some(&Value::Bool(true)) =>
        {
            *value = marker();
        }
        Value::Object(map) => {
            for (key, child) in map {
                if private(key) {
                    *child = marker();
                } else {
                    redact(child);
                }
            }
        }
        Value::Array(items) => items.iter_mut().for_each(redact),
        Value::String(text)
            if text.contains("://")
                || text
                    .trim_start()
                    .to_ascii_lowercase()
                    .starts_with("bearer ") =>
        {
            *value = marker()
        }
        _ => {}
    }
}

fn profiles(key: &str) -> bool {
    matches!(key, "llm_api_profiles" | "llm_mcp_servers")
}

/// Keep non-secret profile metadata and fail closed for opaque legacy blobs.
pub(crate) fn public_value(key: &str, mut value: Value) -> Value {
    if profiles(key) {
        match &mut value {
            Value::Array(items) => {
                for item in items {
                    if !item.is_object() {
                        *item = marker();
                    }
                }
            }
            Value::Null => {}
            _ => return marker(),
        }
    }
    redact(&mut value);
    value
}

/// Construct a new internal request. A plugin cannot supply its own access
/// flag, including when a service wrapper invokes call_next.
pub(crate) fn read_request(payload: &Value, secrets_read: bool) -> Result<Value> {
    let mut request = json!({"key":payload["key"],"default":payload["default"]});
    if secrets_read {
        request["secrets_read"] = Value::Bool(true);
    }
    check_operation("config.get", &request)?;
    Ok(request)
}

pub(crate) fn config_event(payload: &Value) -> Value {
    let mut view = payload.clone();
    redact(&mut view);
    if payload["key"].is_string() {
        view["key"] = payload["key"].clone();
    }
    if payload["key"].as_str().is_some_and(|key| !editable(key)) && payload.get("value").is_some() {
        view["value"] = marker();
    }
    view
}

pub(crate) fn check_broadcast(line: &str) -> Result<()> {
    if line.contains(['\r', '\n', '\0']) {
        return Err(Error::invalid("Expected a single IPC line"));
    }
    let topic = line
        .trim_start_matches('\u{feff}')
        .split_whitespace()
        .next()
        .unwrap_or_default();
    let topic = topic.to_ascii_uppercase();
    let reserved = matches!(
        topic.as_str(),
        "" | "ACTION"
            | "AI_EVENT"
            | "CHAT"
            | "COMPACT"
            | "CONVERSATION_LEFT"
            | "EMOTION"
            | "EXIT"
            | "LAUNCH"
            | "LIP"
            | "MODEL"
            | "OUTFIT_DESCRIPTION"
            | "PET"
            | "POKE_USER"
            | "POSITION_READY"
            | "PREVIEW_MOTION"
            | "REGISTER"
            | "REMINDER_EVENT"
            | "RUNTIME"
            | "SETTINGS"
            | "SHOW_COSTUMES"
            | "SHUTDOWN"
            | "UNREGISTER"
            | "FOCUS_CHAT"
            | "CLOSE_SETTINGS"
            | "OPEN_SETTINGS"
            | "FOCUS_SETTINGS"
    ) || [
        "CHAT_",
        "NATIVE_",
        "PEER_",
        "SCREEN_",
        "SETTINGS_",
        "RUNTIME_",
    ]
    .iter()
    .any(|prefix| topic.starts_with(prefix));
    if reserved {
        return Err(protected());
    }
    Ok(())
}

/// Shared by the RPC supervisor and the Rust application actor. Always
/// validate the final effective command, including callback replacements.
pub fn check_operation(method: &str, payload: &Value) -> Result<()> {
    let key = || {
        payload["key"]
            .as_str()
            .filter(|k| !k.is_empty())
            .ok_or_else(|| Error::invalid("Configuration requires a key"))
    };
    match method {
        "config.get" => {
            let key = key()?;
            if payload["secrets_read"] != true
                && !profiles(key)
                && (private(key)
                    || key.to_ascii_lowercase().contains("key")
                    || (!editable(key) && key.ends_with("_enabled")))
            {
                return Err(protected());
            }
        }
        "config.set" => check_write(key()?, &payload["value"])?,
        "native.config.patch" => {
            let changes = payload["changes"]
                .as_object()
                .ok_or_else(|| Error::invalid("Expected changes"))?;
            for (key, value) in changes {
                check_write(key, value)?;
            }
            if let Some(expected) = payload.get("expected") {
                let expected = expected
                    .as_object()
                    .ok_or_else(|| Error::invalid("Expected previous values"))?;
                for (key, value) in expected {
                    // Reject probes of unrelated values via conflict replies.
                    if !changes.contains_key(key) {
                        return Err(protected());
                    }
                    check_write(key, value)?;
                }
            }
        }
        "ipc.broadcast" => {
            let line = payload["line"]
                .as_str()
                .ok_or_else(|| Error::invalid("Expected an IPC line"))?;
            if line.len() >= 65_536 {
                return Err(Error::invalid("IPC line is too long"));
            }
            check_broadcast(line)?;
        }
        _ => {}
    }
    Ok(())
}
