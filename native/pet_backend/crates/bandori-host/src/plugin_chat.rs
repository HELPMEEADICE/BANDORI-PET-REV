//! Private chat pipe adapter. The runtime remains responsive during plugin
//! callbacks. Replies are accepted only for the original child and profile.
use crate::{
    children::{Kind, Token},
    runtime::{Event, Runtime},
};
use anyhow::{ensure, Result};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::sync::Semaphore;

const FRAME: usize = 2 << 20;
const HOOK_WAIT: Duration = Duration::from_millis(2700);
const TOOL_WAIT: Duration = Duration::from_millis(9500);

pub struct PluginChatState {
    pub(crate) windows: crate::plugins::WindowWork,
    refresh: AtomicU64,
    refreshing: AtomicBool,
    advertised: Option<(Token, u64)>,
    capacity: Arc<Semaphore>,
}
impl Default for PluginChatState {
    fn default() -> Self {
        Self {
            windows: crate::plugins::WindowWork::default(),
            refresh: AtomicU64::new(0),
            refreshing: AtomicBool::new(false),
            advertised: None,
            capacity: Arc::new(Semaphore::new(16)),
        }
    }
}

pub enum PluginReply {
    Snapshot(u64, Option<Value>),
    Before {
        request: u64,
        profile: String,
        result: Option<Value>,
    },
    Tool {
        request: u64,
        profile: String,
        revision: u64,
        result: Option<Value>,
    },
}

fn accepts_event(event: &str) -> bool {
    matches!(
        event,
        "chat.message.sent"
            | "chat.message.received"
            | "llm.response.received"
            | "tts.audio.ready"
            | "tts.playback.finished"
            | "asr.result.received"
    )
}

fn wire(message: Value, fallback: Value) -> String {
    let text = message.to_string();
    if text.len() < FRAME {
        text
    } else {
        fallback.to_string()
    }
}

fn tool_request_matches(msg: &Value, profile: &str) -> bool {
    msg["user_key"] == profile
        && msg["arguments"].is_object()
        && ["id", "plugin_id"].iter().all(|key| {
            msg[key]
                .as_str()
                .is_some_and(|value| !value.is_empty() && value.len() <= 512)
        })
}

fn tool_receipt(
    request: u64,
    result: Option<Value>,
    profile: &str,
    current_profile: &str,
    registration: (Token, u64),
    advertised: Option<(Token, u64)>,
) -> String {
    let unavailable = json!({"kind":"tool_result","request":request,"error":"TOOL_UNAVAILABLE"});
    let message = match result {
        Some(value) if profile == current_profile && advertised == Some(registration) => {
            json!({"kind":"tool_result","request":request,"result":value})
        }
        _ => return unavailable.to_string(),
    };
    wire(message, unavailable)
}

impl Runtime {
    pub fn plugin_chat_refresh(&self, id: Token) {
        let Some(plugins) = &self.plugins else {
            return;
        };
        if self.stopping || self.children.find(&Kind::Chat) != Some(id) {
            return;
        }
        let generation = self
            .plugin_chat_state
            .refresh
            .fetch_add(1, Ordering::Relaxed)
            .wrapping_add(1);
        if self
            .plugin_chat_state
            .refreshing
            .swap(true, Ordering::Relaxed)
        {
            return;
        }
        let client = plugins.client();
        let tx = self.tx.clone();
        tokio::spawn(async move {
            let snapshot = client
                .request_async("chat.snapshot", json!({}), Duration::from_secs(2))
                .await;
            if let Err(e) = &snapshot {
                tracing::warn!(code = e.code(), "Chat plugin registrations unavailable");
            }
            let _ = tx
                .send(Event::PluginChat(
                    id,
                    PluginReply::Snapshot(generation, snapshot.ok()),
                ))
                .await;
        });
    }

    pub fn plugin_chat(&mut self, id: Token, msg: &Value) -> Result<()> {
        if self.stopping || self.children.find(&Kind::Chat) != Some(id) {
            return Ok(());
        }
        let kind = msg["kind"].as_str().unwrap_or_default();
        if !matches!(kind, "notify" | "action" | "before" | "tool_call") {
            return Ok(());
        }
        let Some(plugins) = &self.plugins else {
            return Ok(());
        };
        let client = plugins.client();
        if kind == "notify" {
            if let Some(event) = msg["event"].as_str().filter(|name| accepts_event(name)) {
                ensure!(msg["payload"].is_object(), "Invalid plugin notification");
                client.notify(event, msg["payload"].clone())?;
            }
            return Ok(());
        }
        let revision = self
            .plugin_chat_state
            .advertised
            .filter(|(child, _)| *child == id)
            .map(|(_, rev)| rev);
        let available = revision.is_some();
        let revision = revision.unwrap_or_default();
        let profile = pet_agent::user_key(&self.config.value);
        let permit = self.plugin_chat_state.capacity.clone().try_acquire_owned();
        let tx = self.tx.clone();
        match kind {
            "before" => {
                let Some(request) = msg["id"].as_u64() else {
                    return Ok(());
                };
                if !available || permit.is_err() || !msg["payload"].is_object() {
                    return self.plugin_chat_result(
                        id,
                        PluginReply::Before {
                            request,
                            profile,
                            result: None,
                        },
                    );
                }
                let params = json!({"revision":revision,"payload":msg["payload"]});
                tokio::spawn(async move {
                    let _permit = permit;
                    let result = client
                        .request_async("chat.before", params, HOOK_WAIT)
                        .await
                        .ok();
                    let _ = tx
                        .send(Event::PluginChat(
                            id,
                            PluginReply::Before {
                                request,
                                profile,
                                result,
                            },
                        ))
                        .await;
                });
            }
            "action" if available && permit.is_ok() => {
                let params = json!({"revision":revision,"plugin_id":msg["plugin_id"],"component_id":msg["component_id"],"character":msg["character"]});
                tokio::spawn(async move {
                    let _permit = permit;
                    if let Err(e) = client.request_async("chat.action", params, HOOK_WAIT).await {
                        tracing::debug!(code = e.code(), "Rejected plugin chat action");
                    }
                });
            }
            "tool_call" => {
                let Some(request) = msg["request"].as_u64() else {
                    return Ok(());
                };
                if !available || permit.is_err() || !tool_request_matches(msg, &profile) {
                    return self.plugin_chat_result(
                        id,
                        PluginReply::Tool {
                            request,
                            profile,
                            revision,
                            result: None,
                        },
                    );
                }
                let params = json!({"revision":revision,"id":msg["id"],"plugin_id":msg["plugin_id"],"arguments":msg["arguments"]});
                tokio::spawn(async move {
                    let _permit = permit;
                    let result = client
                        .request_async("chat.tool_call", params, TOOL_WAIT)
                        .await
                        .ok();
                    let _ = tx
                        .send(Event::PluginChat(
                            id,
                            PluginReply::Tool {
                                request,
                                profile,
                                revision,
                                result,
                            },
                        ))
                        .await;
                });
            }
            _ => {}
        }
        Ok(())
    }

    pub fn plugin_chat_result(&mut self, id: Token, reply: PluginReply) -> Result<()> {
        if self.stopping {
            return Ok(());
        }
        let current = self.children.find(&Kind::Chat);
        if matches!(reply, PluginReply::Snapshot(..)) {
            self.plugin_chat_state
                .refreshing
                .store(false, Ordering::Relaxed);
        }
        if current != Some(id) {
            if matches!(reply, PluginReply::Snapshot(..)) {
                if let Some(next) = current {
                    self.plugin_chat_refresh(next);
                }
            }
            return Ok(());
        }
        let Some(child) = self.children.all.get(&id).filter(|c| c.ready && c.active()) else {
            return Ok(());
        };
        match reply {
            PluginReply::Snapshot(generation, snapshot) => {
                if self.plugin_chat_state.refresh.load(Ordering::Relaxed) != generation {
                    self.plugin_chat_refresh(id);
                    return Ok(());
                }
                let snapshot = snapshot.unwrap_or_default();
                self.plugin_chat_state.advertised = None;
                let hooks = snapshot["hooks"] == true;
                let empty = json!({"kind":"contributions","items":[],"hooks":hooks});
                let actions = if snapshot["items"].is_array() {
                    json!({"kind":"contributions","items":snapshot["items"],"hooks":hooks})
                } else {
                    empty.clone()
                };
                child.send(wire(actions, empty))?;
                let empty = json!({"kind":"tools","items":[]});
                let tools = if snapshot["tools"].is_array() {
                    json!({"kind":"tools","items":snapshot["tools"]})
                } else {
                    empty.clone()
                };
                child.send(wire(tools, empty))?;
                self.plugin_chat_state.advertised =
                    snapshot["revision"].as_u64().map(|rev| (id, rev));
            }
            PluginReply::Before {
                request,
                profile,
                result,
            } => {
                let reject = json!({"kind":"before_result","id":request,"cancelled":true});
                let message = match result {
                    Some(v)
                        if profile == pet_agent::user_key(&self.config.value)
                            && v["cancelled"] == false
                            && v["payload"].is_object() =>
                    {
                        json!({"kind":"before_result","id":request,"cancelled":false,"payload":v["payload"]})
                    }
                    _ => reject.clone(),
                };
                child.send(wire(message, reject))?;
            }
            PluginReply::Tool {
                request,
                profile,
                revision,
                result,
            } => {
                child.send(tool_receipt(
                    request,
                    result,
                    &profile,
                    &pet_agent::user_key(&self.config.value),
                    (id, revision),
                    self.plugin_chat_state.advertised,
                ))?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn private_pipe_rejects_forged_events_and_oversize_results() {
        assert!(accepts_event("chat.message.received"));
        assert!(!accepts_event("app.shutdown"));
        assert!(!accepts_event("config.write.before"));
        let rejected = json!({"error":"TOOL_UNAVAILABLE"});
        assert_eq!(
            wire(json!({"result":"x".repeat(FRAME)}), rejected.clone()),
            rejected.to_string()
        );
    }
    #[test]
    fn handles_oversized_reply_without_truncating_json_or_losing_the_request() {
        let fallback = json!({"kind":"tool_result","request":5,"error":"TOOL_UNAVAILABLE"});
        let oversized = json!({"kind":"tool_result","request":5,"result":"爱".repeat(FRAME / 3)});
        assert_eq!(wire(oversized, fallback.clone()), fallback.to_string());
    }

    #[test]
    fn tool_request_and_receipt_recheck_profile_child_generation_and_correlation() {
        let msg = json!({"request":19, "id":"lookup", "plugin_id":"p", "user_key":"u", "arguments":{"city":"上海"}});
        assert!(tool_request_matches(&msg, "u"));
        assert!(!tool_request_matches(&msg, "new"));
        let reply = |profile, registered| {
            let value = tool_receipt(
                19,
                Some(json!({"temperature":20})),
                "u",
                profile,
                (77, 3),
                registered,
            );
            serde_json::from_str::<Value>(&value).unwrap()
        };
        assert_eq!(
            reply("u", Some((77, 3))),
            json!({"kind":"tool_result","request":19,"result":{"temperature":20}})
        );
        let unavailable = json!({"kind":"tool_result","request":19,"error":"TOOL_UNAVAILABLE"});
        for rejected in [
            reply("new", Some((77, 3))),
            reply("u", Some((78, 3))),
            reply("u", Some((77, 4))),
            reply("u", None),
        ] {
            assert_eq!(rejected, unavailable);
        }
        assert_eq!(
            tool_receipt(19, None, "u", "u", (77, 3), Some((77, 3))),
            unavailable.to_string()
        );
    }

    #[test]
    fn chat_notifications_cannot_forge_control_events() {
        for event in [
            "app.started",
            "app.shutdown",
            "config.written",
            "radial.action",
            "plugin.shutdown",
        ] {
            assert!(!accepts_event(event));
        }
        assert!(accepts_event("chat.message.received"));
    }
}
