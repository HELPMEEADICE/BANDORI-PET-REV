use serde_json::{json, Value};
use std::collections::HashSet;
mod interaction;
pub use interaction::{analyze, mood};

fn object(text: &str) -> Value {
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        return v;
    }
    // Model replies can include prose or Markdown fences.
    for (pos, _) in text.match_indices('{') {
        if let Some(Ok(v)) = serde_json::Deserializer::from_str(&text[pos..])
            .into_iter::<Value>()
            .next()
        {
            return v;
        }
    }
    Value::Null
}

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or("").trim()
}

fn bounded(v: &Value, default: i64, min: i64, max: i64) -> i64 {
    let n = match v {
        Value::Bool(b) => i64::from(*b),
        Value::Number(n) => n.as_f64().map(|v| v as i64).unwrap_or(default),
        Value::String(s) => s.trim().parse().unwrap_or(default),
        _ => default,
    };
    n.clamp(min, max)
}

fn clean(v: &Value, limit: usize) -> String {
    let s = string(v).split_whitespace().collect::<Vec<_>>().join(" ");
    let s = s.trim_matches(|c| " ：:，,。.".contains(c));
    match s.char_indices().nth(limit) {
        Some((end, _)) => format!("{}...", s[..end].trim_end()),
        None => s.to_owned(),
    }
}

fn relationship(r: &Value) -> Value {
    if !r.is_object() {
        return json!({});
    }
    let mood = match string(&r["mood"]) {
        m @ ("happy" | "excited" | "soft" | "concerned" | "sad" | "hurt" | "annoyed" | "angry"
        | "shy" | "thoughtful" | "surprised" | "tired") => m,
        _ => "calm",
    };
    let reason = clean(&r["reason"], 100);
    json!({
        "affection_delta": bounded(&r["affection_delta"], 0, -5, 5),
        "trust_delta": bounded(&r["trust_delta"], 0, -5, 5),
        "familiarity_delta": bounded(&r["familiarity_delta"], 1, 0, 3),
        "mood": mood,
        "mood_intensity": bounded(&r["mood_intensity"], 24, 0, 100),
        "reason": if reason.is_empty() { "模型互动分析" } else { &reason }
    })
}

fn memories(items: &Value) -> Vec<Value> {
    let mut seen = HashSet::new();
    items
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|item| {
            let content = clean(&item["content"], 180);
            if content.chars().count() < 3 || !seen.insert(content.clone()) {
                return None;
            }
            let kind = match string(&item["kind"]) {
                k @ ("manual" | "favorite" | "profile" | "preference" | "relationship") => k,
                _ => "note",
            };
            let scope = match string(&item["scope"]).to_ascii_lowercase().as_str() {
                "user" | "global" | "profile" | "shared" => "user",
                "relationship" | "character" | "local" | "char" => "relationship",
                _ if matches!(kind, "profile" | "preference") => "user",
                _ => "relationship",
            };
            Some(json!({
                "scope": scope,
                "kind": kind,
                "content": content,
                "importance": bounded(&item["importance"], 60, 1, 100)
            }))
        })
        .take(6)
        .collect()
}

fn outdated(data: &Value) -> Vec<String> {
    let raw = if !data["outdated"].is_null() {
        &data["outdated"]
    } else if data["superseded"].as_array().is_some_and(|a| !a.is_empty()) {
        &data["superseded"]
    } else {
        &data["remove"]
    };
    let mut seen = HashSet::new();
    raw.as_array()
        .into_iter()
        .flatten()
        .filter_map(|item| {
            let line = string(if item.is_object() {
                &item["content"]
            } else {
                item
            });
            let content = line.split_whitespace().collect::<Vec<_>>().join(" ");
            let key = content.replace(' ', "").to_lowercase();
            (content.chars().count() >= 3 && seen.insert(key)).then_some(content)
        })
        .take(6)
        .collect()
}

pub fn extract(text: &str) -> Value {
    let data = object(text);
    json!({
        "relationship": relationship(&data["relationship"]),
        "memories": memories(&data["memories"]),
        "outdated": outdated(&data)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn handles_fenced_model_output() {
        let v = extract(
            r#"prefix {"relationship":{"trust_delta":"-9","mood":"bad"},"memories":[{"kind":"profile","content":" 中文   内容。"},{"content":"中文 内容"}],"remove":["a b c",{"content":"ABC"}]} suffix"#,
        );
        assert_eq!(v["relationship"]["trust_delta"], -5);
        assert_eq!(v["relationship"]["mood"], "calm");
        assert_eq!(
            v["memories"],
            json!([{"kind":"profile","scope":"user","content":"中文 内容","importance":60}])
        );
        assert_eq!(v["outdated"], json!(["a b c"]));
    }
    #[test]
    fn ignores_malformed_fields() {
        assert_eq!(
            extract(r#"{"relationship":[],"memories":null,"outdated":5}"#),
            extract("invalid")
        );
    }
}
