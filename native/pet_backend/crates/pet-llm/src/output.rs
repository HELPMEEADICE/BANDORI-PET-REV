//! Streaming OpenAI-compatible Chat Completions and Responses frames. Transport
//! chunks need not end on UTF-8 boundaries or align with an SSE event.
use crate::Result;
fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}
#[derive(Debug, PartialEq)]
pub struct Delta {
    pub text: String,
    pub reasoning: String,
}

use serde_json::{json, Value};
use std::collections::BTreeMap;

#[derive(Default, Debug)]
pub struct Call {
    pub id: String,
    pub name: String,
    pub arguments: String,
    pub extra: Value,
}
impl Call {
    pub fn chat_json(&self) -> Value {
        let mut call = json!({"id":self.id,"type":"function","function":{"name":self.name,"arguments":self.arguments}});
        if !self.extra.is_null() {
            call["extra_content"] = self.extra.clone()
        }
        call
    }
}

#[derive(Default, Debug)]
pub struct Output {
    pub text: String,
    pub reasoning: String,
    pub actions: Vec<String>,
    pub sources: Vec<Value>,
    pub usage: Value,
    pub response_id: String,
    pub calls: BTreeMap<usize, Call>,
    pub finish_reason: Value,
    pub complete: bool,
    pub(crate) terminal: bool,
    pub(crate) tags: bool,
    // Index the actions in displayed UTF-8 text. Only the optional speech
    // director reconstructs tags, without ever copying hidden reasoning.
    action_offsets: Vec<(usize, usize)>,
    items: BTreeMap<String, usize>,
    thinking: bool,
    pending: String,
}

impl Output {
    pub fn action_tags(&self) -> impl Iterator<Item = &str> {
        self.action_offsets
            .iter()
            .filter_map(|(_, i)| self.actions.get(*i).map(String::as_str))
    }

    pub fn annotated_text(&self) -> std::borrow::Cow<'_, str> {
        if self.action_offsets.is_empty() {
            return std::borrow::Cow::Borrowed(&self.text);
        }
        let mut content = String::with_capacity(self.text.len());
        let mut start = 0;
        for &(pos, index) in &self.action_offsets {
            let (Some(part), Some(action)) = (self.text.get(start..pos), self.actions.get(index))
            else {
                continue;
            };
            content.push_str(part);
            content.push('[');
            content.push_str(action);
            content.push(']');
            start = pos;
        }
        content.push_str(&self.text[start..]);
        std::borrow::Cow::Owned(content)
    }

    pub fn strip_speaker_prefix(&mut self, prefix: &str) {
        if let Some(rest) = self.text.trim_start().strip_prefix(prefix) {
            let consumed = self.text.len() - rest.trim_start().len();
            self.text.drain(..consumed);
            for (offset, _) in &mut self.action_offsets {
                *offset = offset.saturating_sub(consumed);
            }
        }
    }

    pub(crate) fn append(
        &mut self,
        raw: &str,
        reasoning: &str,
        tx: &mut Vec<Delta>,
        end: bool,
    ) -> Result<()> {
        if !self.tags {
            if !raw.is_empty() || !reasoning.is_empty() {
                self.text.push_str(raw);
                self.reasoning.push_str(reasoning);
                tx.push(Delta {
                    text: raw.into(),
                    reasoning: reasoning.into(),
                });
            }
            return Ok(());
        }
        self.pending.push_str(raw);
        let pending = std::mem::take(&mut self.pending);
        let mut s = pending.as_str();
        let mut text = String::new();
        let mut reason = reasoning.to_string();
        while !s.is_empty() {
            let pos = s.find(['<', '[']).unwrap_or(s.len());
            let dest = if self.thinking {
                &mut reason
            } else {
                &mut text
            };
            dest.push_str(&s[..pos]);
            if pos == s.len() {
                break;
            }
            s = &s[pos..];
            let action = s.starts_with('[');
            let Some(close) = s.find(if action { ']' } else { '>' }) else {
                if !end && s.len() < 128 && !s.contains('\n') {
                    self.pending = s.into();
                    break;
                }
                dest.push(s.as_bytes()[0] as char);
                s = &s[1..];
                continue;
            };
            let token = &s[1..close];
            if action
                && !token.is_empty()
                && token.len() < 128
                && token
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
            {
                if !self.thinking && !token.eq_ignore_ascii_case("done") {
                    if self.action_offsets.len() >= 1024 {
                        return Err("Too many action tags".into());
                    }
                    let index = self
                        .actions
                        .iter()
                        .position(|a| a == token)
                        .unwrap_or_else(|| {
                            self.actions.push(token.to_owned());
                            self.actions.len() - 1
                        });
                    self.action_offsets
                        .push((self.text.len() + text.len(), index));
                }
            } else if !action
                && matches!(
                    token.trim_start_matches('/').to_lowercase().as_str(),
                    "think" | "thinking" | "reasoning" | "analysis"
                )
            {
                self.thinking = !token.starts_with('/');
            } else {
                dest.push_str(&s[..=close]);
            }
            s = &s[close + 1..];
        }
        if !text.is_empty() || !reason.is_empty() {
            self.text.push_str(&text);
            self.reasoning.push_str(&reason);
            tx.push(Delta {
                text,
                reasoning: reason,
            });
        }
        Ok(())
    }

    fn tool(&mut self, item: &Value, index: &Value, done: bool) -> Result<()> {
        let chat =
            item["function"].is_object() || item["type"] == "function" || item["index"].is_number();
        let id = string(if chat { &item["id"] } else { &item["call_id"] });
        let key = if chat {
            id
        } else if item["item_id"].is_string() {
            string(&item["item_id"])
        } else {
            string(&item["id"])
        };
        let index = self
            .items
            .get(key)
            .copied()
            .or_else(|| index.as_u64().filter(|i| *i <= 1024).map(|i| i as usize))
            .or_else(|| {
                (index.is_null() && key.is_empty() && self.calls.len() == 1)
                    .then(|| *self.calls.keys().next().unwrap())
            })
            .unwrap_or_else(|| self.calls.keys().next_back().map_or(0, |i| i + 1));
        if self.calls.len() >= 1024 && !self.calls.contains_key(&index) {
            return Err("Too many tool calls".into());
        }
        if !key.is_empty() {
            if self.items.len() >= 2048 && !self.items.contains_key(key) {
                return Err("Too many tool IDs".into());
            }
            self.items.insert(key.into(), index);
        }
        let call = self.calls.entry(index).or_default();
        if !id.is_empty() {
            call.id = id.to_owned()
        }
        let function = if item["function"].is_object() {
            &item["function"]
        } else {
            item
        };
        let name = string(&function["name"]);
        if !name.is_empty() {
            if chat && !done {
                call.name.push_str(name)
            } else {
                call.name = name.into()
            }
        }
        let args = function["arguments"].as_str().unwrap_or_default();
        if done && !args.is_empty() {
            call.arguments = args.to_owned()
        } else {
            call.arguments.push_str(args)
        }
        if item["extra_content"].is_object() {
            merge(&mut call.extra, &item["extra_content"])
        }
        Ok(())
    }

    pub(crate) fn frame(&mut self, item: &Value, tx: &mut Vec<Delta>) -> Result<()> {
        let kind = string(&item["type"]);
        if !item["error"].is_null()
            || matches!(kind, "error" | "response.failed" | "response.incomplete")
        {
            return Err("模型回复失败或未完成".into());
        }
        if !item.is_object() {
            return Err("Invalid JSON frame".into());
        }
        if item["usage"].is_object() {
            self.usage = item["usage"].clone();
        }
        if let Some(choice) = item["choices"].get(0) {
            let msg = if choice["message"].is_object() {
                self.complete = true;
                &choice["message"]
            } else {
                &choice["delta"]
            };
            if !choice["finish_reason"].is_null() {
                self.finish_reason = choice["finish_reason"].clone();
                self.complete = true
            }
            let reasoning = msg["reasoning_content"]
                .as_str()
                .filter(|s| !s.is_empty())
                .or_else(|| msg["reasoning"].as_str().filter(|s| !s.is_empty()))
                .or_else(|| msg["thinking"].as_str())
                .unwrap_or_default();
            self.append(
                msg["content"].as_str().unwrap_or_default(),
                reasoning,
                tx,
                false,
            )?;
            let tools = msg["tool_calls"].as_array();
            for (position, t) in tools.into_iter().flatten().enumerate() {
                let index = if t["index"].is_null() && tools.is_some_and(|v| v.len() > 1) {
                    json!(position)
                } else {
                    t["index"].clone()
                };
                self.tool(t, &index, false)?;
            }
            if msg["function_call"].is_object() {
                self.tool(&json!({"function":msg["function_call"]}), &json!(0), false)?;
            }
        }
        let delta = item["delta"].as_str().unwrap_or_default();
        match kind {
            "response.text.delta" | "response.output_text.delta" => {
                self.append(delta, "", tx, false)?
            }
            "response.reasoning_summary_text.delta" | "response.reasoning_text.delta" => {
                self.append("", delta, tx, false)?
            }
            "response.output_text.annotation.added" => {
                self.sources.push(item["annotation"].clone())
            }
            "response.output_item.added" | "response.output_item.done"
                if item["item"]["type"] == "function_call" =>
            {
                self.tool(&item["item"], &item["output_index"], true)?;
            }
            "response.function_call_arguments.delta" => self.tool(
                &json!({"arguments":delta,"item_id":item["item_id"]}),
                &item["output_index"],
                false,
            )?,
            "response.function_call_arguments.done" => {
                self.tool(item, &item["output_index"], true)?
            }
            "response.completed"
            | "response.done"
            | "response.created"
            | "response.queued"
            | "response.in_progress"
            | "response" => {
                let response = if item["response"].is_object() {
                    &item["response"]
                } else {
                    item
                };
                if let Some(id) = response["id"].as_str().filter(|id| !id.is_empty()) {
                    self.response_id = id.into();
                }
                if matches!(kind, "response.completed" | "response.done" | "response") {
                    if matches!(
                        response["status"].as_str(),
                        Some("failed" | "incomplete" | "cancelled")
                    ) {
                        return Err("Incomplete response".into());
                    }
                    self.terminal = true;
                    self.finish_reason = response["status"].clone();
                    self.complete = true;
                    if response["usage"].is_object() {
                        self.usage = response["usage"].clone()
                    }
                    let mut needs_text = self.text.is_empty() && self.pending.is_empty();
                    if let Some(t) = response["output_text"].as_str().filter(|_| needs_text) {
                        self.append(t, "", tx, false)?;
                        needs_text = false;
                    }
                    for (index, out) in response["output"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .enumerate()
                    {
                        if out["type"] == "function_call" {
                            self.tool(out, &json!(index), true)?
                        }
                        if needs_text {
                            for part in out["content"].as_array().into_iter().flatten() {
                                if part["type"] == "output_text" || part["type"] == "text" {
                                    self.append(
                                        part["text"].as_str().unwrap_or_default(),
                                        "",
                                        tx,
                                        false,
                                    )?
                                }
                            }
                        }
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }
}
fn merge(dest: &mut Value, src: &Value) {
    if let (Some(a), Some(b)) = (dest.as_object_mut(), src.as_object()) {
        for (k, v) in b {
            merge(a.entry(k).or_insert(Value::Null), v)
        }
    } else {
        *dest = src.clone()
    }
}

#[test]
fn speech_preserves_tag_positions_but_never_includes_private_reasoning() {
    let mut output = Output {
        tags: true,
        ..Default::default()
    };
    let mut deltas = vec![];
    for chunk in [
        "<think>secret[cry]</think> 【甲】 [sm",
        "ile]哈[smile]哈🙂[wink]",
    ] {
        output.append(chunk, "", &mut deltas, false).unwrap();
    }
    assert_eq!(output.actions, ["smile", "wink"]);
    assert_eq!(output.reasoning, "secret");
    assert_eq!(
        output.annotated_text(),
        " 【甲】 [smile]哈[smile]哈🙂[wink]"
    );
    output.strip_speaker_prefix("【甲】");
    assert_eq!(output.text, "哈哈🙂");
    assert_eq!(output.annotated_text(), "[smile]哈[smile]哈🙂[wink]");
    assert_eq!(
        output.action_tags().collect::<Vec<_>>(),
        ["smile", "smile", "wink"]
    );
}
