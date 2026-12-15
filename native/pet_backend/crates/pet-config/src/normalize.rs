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
