//! Deterministic estimates for providers that omit usage. These match the
//! existing mixed-language estimator, not a vendor's billing tokenizer.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::VecDeque;

#[derive(Debug, Default, Copy, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Usage {
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub total_tokens: u64,
    pub estimated: bool,
}

fn count(value: &Value) -> u64 {
    match value {
        Value::Bool(v) => u64::from(*v),
        Value::String(v) => v.trim().parse().unwrap_or_default(),
        _ => value
            .as_u64()
            .unwrap_or_else(|| value.as_f64().unwrap_or_default() as u64),
    }
}
impl Usage {
    pub fn normalize(v: &Value) -> Self {
        let input_tokens = count(v.get("input_tokens").unwrap_or(&v["prompt_tokens"]));
        let output_tokens = count(v.get("output_tokens").unwrap_or(&v["completion_tokens"]));
        let total = count(&v["total_tokens"]);
        Self {
            input_tokens,
            output_tokens,
            total_tokens: if total == 0 {
                input_tokens.saturating_add(output_tokens)
            } else {
                total
            },
            estimated: v["estimated"] == true,
        }
    }
    pub fn for_round(usage: &Value, body: &Value, output: impl FnOnce() -> u64) -> Self {
        let normalized = Self::normalize(usage);
        if normalized.total_tokens > 0 || (body.get("input").is_some() && usage.is_object()) {
            return normalized;
        }
        let input_tokens = request(body);
        let output_tokens = output();
        Self {
            input_tokens,
            output_tokens,
            total_tokens: input_tokens.saturating_add(output_tokens),
            estimated: true,
        }
    }
    pub fn merge(&mut self, other: Self) {
        self.input_tokens = self.input_tokens.saturating_add(other.input_tokens);
        self.output_tokens = self.output_tokens.saturating_add(other.output_tokens);
        self.total_tokens = self.total_tokens.saturating_add(other.total_tokens);
        self.estimated |= other.estimated;
    }
}

#[derive(Default)]
struct Counts {
    cjk: u64,
    ascii: u64,
    other: u64,
    punctuation: u64,
    has_text: bool,
}
impl Counts {
    fn add(&mut self, s: &str) {
        self.has_text |= !s.is_empty();
        for c in s.chars() {
            match c {
                '\u{3040}'..='\u{30ff}'
                | '\u{3400}'..='\u{4dbf}'
                | '\u{4e00}'..='\u{9fff}'
                | '\u{f900}'..='\u{faff}'
                | '\u{ac00}'..='\u{d7af}' => self.cjk += 1,
                'a'..='z' | 'A'..='Z' | '0'..='9' | '_' => self.ascii += 1,
                _ => {
                    // The legacy heuristic counts non-ASCII punctuation twice.
                    self.other += u64::from(!c.is_ascii());
                    self.punctuation += u64::from(
                        !c.is_alphanumeric()
                            && !c.is_whitespace()
                            && !matches!(c, '\u{1c}'..='\u{1f}'),
                    );
                }
            }
        }
    }
    fn tokens(self) -> u64 {
        (self.cjk + self.ascii.div_ceil(4) + self.other.div_ceil(2) + self.punctuation.div_ceil(2))
            .max(u64::from(self.has_text))
    }
}
pub fn text(input: &str) -> u64 {
    let mut counts = Counts::default();
    counts.add(input);
    counts.tokens()
}

/// Include arguments in estimates without allocating a second copy of a large
/// reply. Counts are order-independent; round each class only once.
pub fn output(out: &pet_llm::Output) -> u64 {
    let mut counts = Counts::default();
    counts.add(&out.text);
    for action in out.action_tags() {
        counts.add("[]");
        counts.add(action);
    }
    counts.add(&out.reasoning);
    for call in out.calls.values() {
        counts.add(&call.name);
        counts.add(&call.arguments);
    }
    counts.tokens()
}

pub fn value(v: &Value) -> u64 {
    match v {
        Value::Null => 0,
        Value::String(s) => text(s),
        Value::Array(items) => items
            .iter()
            .map(|item| {
                if matches!(item["type"].as_str(), Some("image_url" | "input_image")) {
                    765
                } else {
                    value(item)
                }
            })
            .sum(),
        Value::Object(fields) => fields.iter().map(|(k, v)| text(k) + value(v)).sum(),
        _ => text(&v.to_string()),
    }
}
fn str_tokens(v: &Value) -> u64 {
    v.as_str().map_or(0, text)
}

pub fn message(m: &Value) -> u64 {
    if !m.is_object() {
        return 0;
    }
    3 + str_tokens(&m["role"])
        + value(&m["content"])
        + str_tokens(&m["name"])
        + value(&m["tool_calls"])
        + str_tokens(&m["tool_call_id"])
}
pub fn messages(rows: &[Value]) -> u64 {
    3 + rows.iter().map(message).sum::<u64>()
}
pub fn request(body: &Value) -> u64 {
    let input = if let Some(rows) = body["messages"].as_array() {
        messages(rows)
    } else {
        value(&body["input"]) + str_tokens(&body["instructions"])
    };
    input + value(&body["tools"])
}

/// Visit newest to oldest. Each earlier message contributes to all pending
/// untracked replies. Unlimited history needs only a counter, and a rolling
/// limit needs one flag per message in that window. No copies of chat text.
#[derive(Debug)]
pub struct HistoryUsage {
    limit: usize,
    overhead: u64,
    pending: u64,
    recent: VecDeque<bool>,
    pub estimate: Usage,
    pub requests: u64,
}

impl HistoryUsage {
    pub fn new(overhead: u64, limit: usize) -> Self {
        Self {
            limit,
            overhead,
            pending: 0,
            recent: VecDeque::new(),
            estimate: Usage::default(),
            requests: 0,
        }
    }

    pub fn add(&mut self, role: &str, content_tokens: u64, reasoning: &str, tracked: bool) {
        let cost = (3 + text(role)).saturating_add(content_tokens);
        let input = &mut self.estimate.input_tokens;
        *input = input.saturating_add(cost.saturating_mul(self.pending));
        if self.limit > 0
            && self.recent.len() == self.limit
            && self.recent.pop_front() == Some(true)
        {
            self.pending -= 1;
        }
        let missing = role == "assistant" && !tracked;
        if self.limit > 0 {
            self.recent.push_back(missing);
        }
        if missing {
            *input = input.saturating_add(self.overhead).saturating_add(3);
            self.estimate.output_tokens = self
                .estimate
                .output_tokens
                .saturating_add(content_tokens)
                .saturating_add(text(reasoning));
            self.requests += 1;
            self.pending += 1;
            self.estimate.estimated = true;
        }
        self.estimate.total_tokens = input.saturating_add(self.estimate.output_tokens);
    }
}

pub fn history_limit(cfg: &Value, compact: bool) -> usize {
    let (key, default) = if compact {
        ("llm_compact_history_message_limit", 12)
    } else {
        ("llm_chat_history_message_limit", 40)
    };
    match cfg[key].as_u64().unwrap_or(default) {
        0 => 0,
        n => n.clamp(2, 100) as usize,
    }
}

fn decimal(n: u64) -> String {
    let mut digits = n.to_string();
    let mut index = digits.len();
    while index > 3 {
        index -= 3;
        digits.insert(index, ',');
    }
    digits
}

pub fn summary(language: &str, stats: &Value) -> String {
    let tr = |key: &str| crate::translation(language, key).unwrap_or("");
    let number = |field: &str| decimal(count(&stats[field]));
    let mut note = String::new();
    for (field, key) in [
        (
            "estimated_request_count",
            "ChatCommand.tokens_estimated_requests",
        ),
        ("untracked_count", "ChatCommand.tokens_untracked"),
    ] {
        if count(&stats[field]) != 0 {
            note.push('\n');
            note.push_str(&tr(key).replace("{count}", &number(field)));
        }
    }
    let mut out = tr("ChatCommand.tokens_result")
        .replace(
            "{estimated_note}",
            if stats["estimated"] == true {
                tr("ChatCommand.tokens_contains_estimate")
            } else {
                ""
            },
        )
        .replace("{untracked_note}", &note)
        .replace(
            "{history_message_limit}",
            &match stats["history_message_limit"].as_u64() {
                Some(0) => tr("SettingsWindow.llm_history_message_limit_unlimited").to_owned(),
                Some(n) => decimal(n),
                None => "-".to_string(),
            },
        );
    for (key, field) in [
        ("total", "total_tokens"),
        ("input", "input_tokens"),
        ("output", "output_tokens"),
        ("message_count", "message_count"),
        ("next_history_message_count", "next_history_message_count"),
        ("next_input", "next_input_tokens"),
        ("next_history_tokens", "next_history_tokens"),
        ("next_context_tokens", "next_context_tokens"),
        ("requests", "request_count"),
    ] {
        out = out.replace(&format!("{{{key}}}"), &number(field));
    }
    out
}

/// A zero limit preserves the user's unlimited setting. System instructions
/// and the current turn are never silently truncated. Prefer complete turns.
pub fn trim_history(rows: &mut Vec<Value>, budget: u64) {
    if budget == 0 || rows.len() <= 2 {
        return;
    }
    let start = usize::from(rows[0]["role"] == "system");
    let anchor = rows
        .iter()
        .rposition(|m| m["role"] == "user")
        .unwrap_or(rows.len() - 1);
    if anchor <= start {
        return;
    }
    let mut remaining = budget.saturating_sub(messages(&rows[..start]));
    let mut first = anchor;
    for i in (start..rows.len()).rev() {
        let cost = message(&rows[i]);
        if cost > remaining && i < anchor {
            break;
        }
        remaining = remaining.saturating_sub(cost);
        if rows[i]["role"] == "user" {
            first = i;
        }
    }
    rows.drain(start..first);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn estimates_and_reports_are_distinct_and_can_be_merged() {
        let mut u = Usage::normalize(
            &json!({"prompt_tokens":" 30 ", "completion_tokens":2, "total_tokens":0}),
        );
        assert_eq!(u.total_tokens, 32);
        let messages = json!({"messages":[{"role":"user","content":"测试"}]});
        u.merge(Usage::for_round(&Value::Null, &messages, || text("好")));
        assert_eq!(u.total_tokens, 42);
        assert!(u.estimated);
        assert_eq!(
            value(&json!([{"type":"input_image","image_url":"a".repeat(20000)}])),
            765
        );
        assert_eq!(text("   "), 1);
        assert_eq!(text(""), 0);
    }
    #[test]
    fn configured_budget_preserves_the_last_turn() {
        let mut v = vec![
            json!({"role":"system","content":"system"}),
            json!({"role":"user","content":"past"}),
            json!({"role":"assistant","content":"response"}),
            json!({"role":"user","content":"current"}),
        ];
        trim_history(&mut v, 0);
        assert_eq!(v.len(), 4);
        trim_history(&mut v, 2);
        assert_eq!(v.len(), 2);
        assert_eq!(v[1]["content"], "current");
    }
}
