//! Map local Codex JSON events to the existing AI_EVENT overlay schema.
use pet_agent::translation;
use serde_json::{json, Value};

pub struct Overlay {
    pub source: String,
    pub character: String,
    pub language: String,
}
fn compact(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.trim().to_owned(),
        Value::Array(a) => a
            .iter()
            .map(compact)
            .filter(|v| !v.is_empty())
            .collect::<Vec<_>>()
            .join(" "),
        Value::Object(_) => first(
            value,
            &[
                "text", "content", "message", "delta", "summary", "command", "cmd", "name",
                "status",
            ],
        ),
        _ => value.to_string(),
    }
}
fn first(event: &Value, fields: &[&str]) -> String {
    fields
        .iter()
        .map(|k| compact(&event[*k]))
        .find(|s| !s.is_empty())
        .unwrap_or_default()
}
impl Overlay {
    pub fn tr(&self, key: &str) -> &'static str {
        translation(&self.language, &format!("AiEvent.{key}")).unwrap_or_default()
    }
    pub fn event(&self, state: &str, title: &str, text: &str) -> Value {
        // Avoid oversized messages on the 64 KiB v1 queue. The original bytes
        // are still echoed to the caller's console unless --no-echo was given.
        let mut v = json!({"source":self.source,"state":state,"title":self.tr(title),"text":text.chars().take(4096).collect::<String>()});
        if !self.character.is_empty() {
            v["character"] = json!(self.character);
        }
        match state {
            "error" => v["action"] = json!("surprised"),
            "tool" | "thinking" => v["action"] = json!("thinking"),
            _ => {}
        }
        v
    }
    pub fn line(&self, line: &str) -> Option<Value> {
        let Ok(event) = serde_json::from_str::<Value>(line) else {
            let mut v = self.event("stream", "codex_output", line);
            v["mode"] = json!("append");
            return Some(v);
        };
        let item = &event["item"];
        let kind = format!(
            "{} {} {}",
            first(&event, &["type", "event", "kind"]),
            first(&event, &["name", "status"]),
            first(item, &["type", "status"])
        )
        .to_lowercase();
        let mut text = first(
            &event,
            &[
                "message", "content", "text", "delta", "summary", "command", "cmd", "name",
            ],
        );
        if text.is_empty() {
            text = compact(item);
        }
        let has = |keys: &[&str]| keys.iter().any(|k| kind.contains(k));
        if has(&["error", "failed"]) || text.to_lowercase().contains("error") {
            Some(self.event("error", "codex_error", &text))
        } else if has(&["exec", "tool", "command", "apply_patch", "shell"]) {
            Some(self.event("tool", "codex_tool", &text))
        } else if has(&["reason", "think", "plan", "start"]) {
            Some(self.event("thinking", "codex_thinking", &text))
        } else if has(&["delta", "stream"]) {
            if text.is_empty() {
                return None;
            }
            let mut v = self.event("stream", "", &text);
            v["mode"] = json!("append");
            Some(v)
        } else if has(&["message", "output", "response"]) {
            (!text.is_empty()).then(|| self.event("stream", "codex_output", &text))
        } else if has(&["complete", "done", "finish"]) {
            Some(self.event(
                "done",
                "codex_done",
                if text.is_empty() {
                    self.tr("task_done")
                } else {
                    &text
                },
            ))
        } else if !text.is_empty() {
            let mut v = self.event("stream", "", &text);
            v["title"] = json!("Codex");
            Some(v)
        } else {
            None
        }
    }
}

pub fn language() -> String {
    let cfg = crate::data_dir()
        .ok()
        .map(|dir| crate::read_catalog(&dir, "config.json"))
        .unwrap_or_default();
    cfg["language"]
        .as_str()
        .map(str::to_owned)
        .or_else(|| {
            std::env::var("LANG")
                .ok()
                .map(|s| s.split('.').next().unwrap_or_default().to_owned())
        })
        .unwrap_or_else(|| "zh_CN".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn maps_delta_error_nested_tool_and_done() {
        let ui = Overlay {
            source: "codex".into(),
            character: "a".into(),
            language: "zh_CN".into(),
        };
        let event = ui
            .line(&json!({"type":"response.delta","delta":"🐈"}).to_string())
            .unwrap();
        assert_eq!(event["text"], "🐈");
        assert_eq!(event["mode"], "append");
        assert_eq!(event["character"], "a");
        assert_eq!(
            ui.line(&json!({"type":"error"}).to_string()).unwrap()["action"],
            "surprised"
        );
        assert_eq!(ui.line(&json!({"type":"item.started","item":{"type":"command_execution","command":"fixture"}}).to_string()).unwrap()["state"],"tool");
        assert_eq!(
            ui.line(&json!({"type":"turn.completed"}).to_string())
                .unwrap()["state"],
            "done"
        );
        assert!(!ui.tr("codex_done").is_empty());
    }
}
