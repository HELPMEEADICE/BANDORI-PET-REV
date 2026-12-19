//! Streaming OpenAI-compatible Chat Completions and Responses frames. Transport
//! chunks need not end on UTF-8 boundaries or align with an SSE event.
use crate::{config::string, ReplyEvent, Result};
use serde_json::{json, Value};
use std::{collections::BTreeMap, sync::mpsc::Sender};

#[derive(Default, Debug)]
pub(crate) struct Call {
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
pub(crate) struct Output {
    pub text: String,
    pub reasoning: String,
    pub actions: Vec<String>,
    pub sources: Vec<Value>,
    pub usage: Value,
    pub response_id: String,
    pub calls: BTreeMap<usize, Call>,
    complete: bool,
    thinking: bool,
    pending: String,
}

impl Output {
    fn append(
        &mut self,
        raw: &str,
        reasoning: &str,
        tx: &Sender<ReplyEvent>,
        end: bool,
    ) -> Result<()> {
        self.pending.push_str(raw);
        let mut s = std::mem::take(&mut self.pending);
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
            s.drain(..pos);
            let action = s.starts_with('[');
            let Some(close) = s.find(if action { ']' } else { '>' }) else {
                if !end && s.len() < 128 && !s.contains('\n') {
                    self.pending = s;
                    break;
                }
                dest.push(s.remove(0));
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
                if !token.eq_ignore_ascii_case("done") && !self.actions.iter().any(|a| a == token) {
                    self.actions.push(token.to_owned())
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
            s.drain(..=close);
        }
        if !text.is_empty() || !reason.is_empty() {
            self.text.push_str(&text);
            self.reasoning.push_str(&reason);
            tx.send(ReplyEvent::Delta {
                text,
                reasoning: reason,
            })
            .map_err(|_| "聊天窗口已关闭")?;
        }
        Ok(())
    }

    fn tool(&mut self, item: &Value, index: &Value, done: bool) -> Result<()> {
        let index = if index.is_null() {
            0
        } else {
            index
                .as_u64()
                .filter(|n| *n <= 1024)
                .ok_or("无效的工具索引")? as usize
        };
        let call = self.calls.entry(index).or_default();
        let id = string(if item["call_id"].is_string() {
            &item["call_id"]
        } else {
            &item["id"]
        });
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
            call.name = name.into()
        }
        let args = function["arguments"].as_str().unwrap_or_default();
        if done {
            call.arguments = args.to_owned()
        } else {
            call.arguments.push_str(args)
        }
        if item["extra_content"].is_object() {
            call.extra = item["extra_content"].clone()
        }
        Ok(())
    }

    fn frame(&mut self, item: &Value, tx: &Sender<ReplyEvent>) -> Result<()> {
        let kind = string(&item["type"]);
        if !item["error"].is_null()
            || matches!(kind, "error" | "response.failed" | "response.incomplete")
        {
            let e = [
                &item["error"]["message"],
                &item["response"]["error"]["message"],
                &item["message"],
            ]
            .into_iter()
            .map(string)
            .find(|m| !m.is_empty())
            .unwrap_or("模型回复失败或未完成");
            return Err(e.chars().take(600).collect());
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
                self.complete = true
            }
            let reasoning = msg["reasoning_content"]
                .as_str()
                .or_else(|| msg["reasoning"].as_str())
                .unwrap_or_default();
            self.append(
                msg["content"].as_str().unwrap_or_default(),
                reasoning,
                tx,
                false,
            )?;
            for (i, t) in msg["tool_calls"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                let index = if t["index"].is_null() {
                    json!(i)
                } else {
                    t["index"].clone()
                };
                self.tool(t, &index, false)?;
            }
        }
        let delta = item["delta"].as_str().unwrap_or_default();
        match kind {
            "response.output_text.delta" => self.append(delta, "", tx, false)?,
            "response.reasoning_summary_text.delta" | "response.reasoning_text.delta" => {
                self.append("", delta, tx, false)?
            }
            "response.output_text.annotation.added" => {
                self.sources.push(item["annotation"].clone())
            }
            "response.output_item.added" | "response.output_item.done"
                if item["item"]["type"] == "function_call" =>
            {
                self.tool(
                    &item["item"],
                    &item["output_index"],
                    kind.ends_with(".done"),
                )?;
            }
            "response.function_call_arguments.delta" => {
                self.tool(&json!({"arguments":delta}), &item["output_index"], false)?
            }
            "response.function_call_arguments.done" => {
                self.tool(item, &item["output_index"], true)?
            }
            "response.completed" | "response.created" | "response" => {
                let response = if item["response"].is_object() {
                    &item["response"]
                } else {
                    item
                };
                self.response_id = string(&response["id"]).into();
                if kind != "response.created" {
                    self.complete = true;
                    if response["usage"].is_object() {
                        self.usage = response["usage"].clone()
                    }
                    let needs_text = self.text.is_empty() && self.pending.is_empty();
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
                                if part["type"] == "output_text" {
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

    fn line(&mut self, line: &[u8], tx: &Sender<ReplyEvent>) -> Result<bool> {
        let line = std::str::from_utf8(line)
            .map_err(|_| "模型返回了无效的 UTF-8 数据")?
            .trim()
            .trim_start_matches('\u{feff}');
        if line.is_empty()
            || line.starts_with(':')
            || line.starts_with("event:")
            || line.starts_with("id:")
            || line.starts_with("retry:")
        {
            return Ok(false);
        }
        let payload = line.strip_prefix("data:").unwrap_or(line).trim();
        if payload == "[DONE]" {
            self.complete = true;
            return Ok(true);
        }
        if payload.is_empty() {
            return Ok(false);
        }
        let frame: Value =
            serde_json::from_str(payload).map_err(|_| "模型返回无效的流式 JSON 数据")?;
        self.frame(&frame, tx)?;
        Ok(false)
    }

    pub async fn read(mut response: reqwest::Response, tx: &Sender<ReplyEvent>) -> Result<Self> {
        if !response.status().is_success() {
            return Err(format!("模型请求失败（HTTP {}）", response.status()));
        }
        let mut out = Self::default();
        let mut pending = Vec::new();
        let mut bytes = 0usize;
        'stream: while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|e| e.without_url().to_string())?
        {
            bytes += chunk.len();
            if bytes > 64 * 1024 * 1024 {
                return Err("模型回复超过大小限制".into());
            }
            for line in chunk.split_inclusive(|b| *b == b'\n') {
                pending.extend_from_slice(line);
                if pending.ends_with(b"\n") {
                    if out.line(&pending, tx)? {
                        pending.clear();
                        break 'stream;
                    }
                    pending.clear();
                }
            }
        }
        if !pending.is_empty() {
            out.line(&pending, tx)?;
        }
        out.append("", "", tx, true)?;
        if !out.complete {
            if !out.calls.is_empty() {
                return Err("工具指令不完整，已取消执行".into());
            }
            return Err("模型回复意外中断，未保存不完整的消息".into());
        }
        if out.text.trim().is_empty() && out.calls.is_empty() {
            return Err("模型未返回可显示的内容".into());
        }
        Ok(out)
    }
}
