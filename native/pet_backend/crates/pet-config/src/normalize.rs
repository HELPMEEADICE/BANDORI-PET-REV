//! Validation shared by native settings consumers and the Python bridge.
pub fn user_key(raw: &str) -> String {
    let mut key = String::new();
    let mut space = false;
    for ch in raw.trim().chars() {
        if matches!(ch, '\r' | '\t' | '\n') {
            if !space {
                key.push(' ');
            }
            space = true;
        } else {
            key.push(ch);
            space = false;
        }
    }
    if key.starts_with("__role__:") {
        key.replace_range(.."__role__:".len(), "role-");
    }
    key.chars().take(80).collect()
}

pub fn history_limit(value: i64) -> i64 {
    if value == 0 {
        0
    } else {
        value.clamp(2, 100)
    }
}

pub fn choice<'a>(raw: &str, fallback: &'a str, alternatives: &[&'a str]) -> &'a str {
    alternatives
        .iter()
        .copied()
        .find(|v| *v == raw)
        .unwrap_or(fallback)
}

pub fn engine(raw: &str) -> &'static str {
    choice(
        &raw.to_lowercase(),
        "bing_cn",
        &["bing", "google", "duckduckgo", "baidu"],
    )
}

pub fn transport(raw: &str) -> &'static str {
    choice(&raw.to_lowercase(), "stdio", &["http", "native"])
}

/// The same screen policy is used for loaded state, IPC edits and Qt drafts.
pub const SCREEN_LIMITS: [(&str, i64, i64, i64); 2] = [
    ("screen_awareness_interval_minutes", 30, 5, 120),
    ("screen_awareness_max_screenshot_width", 1920, 640, 1920),
];

pub const SCREEN_CHOICES: [&str; 3] = [
    "screen_awareness_character_mode",
    "screen_awareness_model_mode",
    "screen_awareness_display_mode",
];

pub fn screen_choice(key: &str, raw: &str) -> &'static str {
    let raw = raw.trim();
    match key {
        "screen_awareness_character_mode" => choice(raw, "random_visible", &["default", "fixed"]),
        "screen_awareness_model_mode" => choice(&raw.to_lowercase(), "main", &["aux"]),
        "screen_awareness_display_mode" => choice(&raw.to_lowercase(), "floating", &["system"]),
        _ => "",
    }
}

pub fn screen_settings(object: &mut serde_json::Map<String, serde_json::Value>) {
    use serde_json::{json, Value};
    for (key, default, min, max) in SCREEN_LIMITS {
        if let Some(value) = object.get_mut(key) {
            let number = match value {
                Value::Bool(b) => i64::from(*b),
                Value::Number(n) => n.as_f64().map_or(default, |v| v as i64),
                Value::String(text) => text
                    .trim()
                    .parse::<i128>()
                    .map_or(default, |n| n.clamp(-1, max.into()) as i64),
                _ => default,
            };
            *value = json!(number.clamp(min, max));
        }
    }
    for key in SCREEN_CHOICES {
        if let Some(value) = object.get_mut(key) {
            *value = json!(screen_choice(key, value.as_str().unwrap_or_default()));
        }
    }
    if let Some(value) = object.get_mut("screen_awareness_enabled") {
        // Never infer consent from a non-empty string or number.
        *value = json!(value.as_bool() == Some(true));
    }
    for key in [
        "screen_awareness_include_process_name",
        "screen_awareness_include_window_title",
    ] {
        if let Some(value) = object.get_mut(key) {
            let include = match value {
                Value::Bool(flag) => *flag,
                Value::String(text) => !text.is_empty(),
                Value::Number(number) => number.as_f64() != Some(0.0),
                Value::Array(items) => !items.is_empty(),
                Value::Object(entries) => !entries.is_empty(),
                Value::Null => false,
            };
            *value = json!(include);
        }
    }
    if let Some(value) = object.get_mut("screen_awareness_character") {
        *value = json!(value.as_str().unwrap_or_default().trim());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_keys_and_limits() {
        assert_eq!(user_key(" __role__:愛\t\n音 "), "role-愛 音");
        assert_eq!(user_key(&"花".repeat(100)).chars().count(), 80);
        assert_eq!(history_limit(0), 0);
        assert_eq!(history_limit(-1), 2);
        assert_eq!(history_limit(101), 100);
        assert_eq!(transport("HTTP"), "http");
        assert_eq!(engine("other"), "bing_cn");
    }
}
