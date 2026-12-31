use super::{
    audio::Pending,
    hub::{Hub, Session},
    Result,
};
use crate::{context::text, Event};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    sync::oneshot,
    time::{interval_at, timeout, Instant, MissedTickBehavior},
};

const METHODS: &[&str] = &[
    "state.get",
    "history.list",
    "history.messages",
    "chat.select",
    "chat.new",
    "chat.send",
    "chat.stop",
    "chat.retry",
    "history.delete_conversation",
    "tts.replay",
];
const ERRORS: &[&str] = &[
    "BUSY",
    "GROUP_UNSUPPORTED",
    "INVALID_CHARACTER",
    "INVALID_CONVERSATION_ID",
    "INVALID_MESSAGE",
    "INVALID_PARAMS",
    "INVALID_TEXT",
    "METHOD_NOT_FOUND",
    "NOT_FOUND",
    "NOT_RETRYABLE",
    "PROFILE_UNAVAILABLE",
    "TTS_UNAVAILABLE",
    "UNAVAILABLE",
    "TIMEOUT",
    "INTERNAL_ERROR",
];
const POLL: Duration = Duration::from_millis(120);

pub(super) fn response(id: &Value, result: Result<Value>) -> Value {
    match result {
        Ok(value) => json!({"v":1,"id":id,"ok":true,"result":value}),
        Err(code) => json!({"v":1,"id":id,"ok":false,"error":{"code":code,"message":code}}),
    }
}

fn valid_name(v: &Value, limit: usize) -> bool {
    v.as_str()
        .is_some_and(|s| !s.is_empty() && s.chars().count() <= limit)
}

fn parameters(method: &str, input: Option<&Value>) -> Result<Value> {
    let mut params = input.cloned().unwrap_or_else(|| json!({}));
    let fields = params.as_object_mut().ok_or("INVALID_PARAMS")?;
    if !METHODS.contains(&method) {
        return Err("METHOD_NOT_FOUND");
    }
    // No device-provided tool list, attachments, origin, or stream binding.
    if method == "chat.send" {
        let raw = params["text"].as_str().ok_or("INVALID_TEXT")?;
        if raw.len() > 16 * 1024 || raw.trim().is_empty() {
            return Err("INVALID_TEXT");
        }
        return Ok(json!({"text":raw.trim()}));
    }
    fields.retain(|k, _| !k.starts_with('_'));
    Ok(params)
}

fn capabilities(cfg: &Value) -> Value {
    let llm = ["llm_api_url", "llm_api_key", "llm_model_id"]
        .iter()
        .all(|&key| !text(&cfg[key]).is_empty());
    let tts = cfg["tts_enabled"] == true;
    let status = |configured: bool, error: &Value| {
        if !configured {
            "unconfigured"
        } else if !text(error).is_empty() {
            "recent_failure"
        } else {
            "configured"
        }
    };
    json!({"privateHistory":true,"remoteChat":llm,"tts":tts,
        "llmStatus":status(llm,&cfg["companion_llm_last_error"]),
        "ttsStatus":status(tts,&cfg["companion_tts_last_error"]),
        "actions":true,"memory":true,"relationship":true,"webSearch":false,
        "attachments":false,"asr":false,"mcp":false,"computerUse":false})
}

#[derive(Default)]
struct StatePoll {
    stable: Option<Value>,
    revision: Value,
    stream: String,
}
impl StatePoll {
    fn params(&self, profile: &str) -> Value {
        let mut params = json!({"_profile": profile});
        if self.revision.is_array() {
            params["_ifRevision"] = self.revision.clone();
        }
        params
    }

    fn receive(&mut self, hub: &Hub, profile: &str, mut state: Value, permit: &crate::Permit) {
        let Some(row) = state.as_object_mut() else {
            return;
        };
        let stream = match row.remove("streamingText") {
            Some(Value::String(text)) => text,
            _ => String::new(),
        };
        if row.remove("_unchanged") == Some(Value::Bool(true)) {
            if !self.revision.is_array() {
                return;
            }
        } else {
            self.revision = row.remove("_revision").unwrap_or_default();
            if self.stable.as_ref() != Some(&state) {
                self.stable = Some(state.clone());
                state["streamingText"] = json!(stream);
                hub.publish(profile, "state.changed", state, permit);
            }
        }
        if self.stream != stream {
            let Some(stable) = &self.stable else {
                return;
            };
            self.stream = stream;
            hub.publish(
                profile,
                "generation.delta",
                json!({"text":self.stream,"conversationId":stable["conversationId"],
                    "isGenerating":stable["isGenerating"].as_bool().unwrap_or(false)}),
                permit,
            );
        }
    }
}

/// Private in-process permission for one Chat operation. The host checks
/// both the profile and the requesting login before forwarding anything.
#[derive(Clone)]
pub struct ChatPermit {
    profile: crate::Permit,
    device: Option<crate::Permit>,
}

impl ChatPermit {
    pub fn valid(&self) -> bool {
        self.profile.valid() && self.device.as_ref().is_none_or(crate::Permit::valid)
    }
}

impl Hub {
    async fn chat(
        &self,
        source: String,
        method: &str,
        params: Value,
        permit: &ChatPermit,
    ) -> Result<Value> {
        if !self.active() || !permit.valid() {
            return Err("UNAVAILABLE");
        }
        let (reply, result) = oneshot::channel();
        if !self.ctx.send(Event::Chat {
            permit: permit.clone(),
            source,
            method: method.to_owned(),
            params,
            reply,
        }) {
            return Err("BUSY");
        }
        let response = timeout(Duration::from_millis(3500), result)
            .await
            .map_err(|_| "TIMEOUT")?
            .map_err(|_| "UNAVAILABLE")?;
        if !permit.valid() {
            return Err("PROFILE_UNAVAILABLE");
        }
        response.map_err(|message| {
            ERRORS
                .iter()
                .copied()
                .find(|&code| code == message)
                .unwrap_or("INTERNAL_ERROR")
        })
    }

    /// Precisely one state RPC is outstanding while active-profile devices
    /// are ready. No clients means no timer, requests or chat subprocess.
    pub async fn poll(&self) {
        let mut changed = self.changed();
        let mut settings = self.ctx.settings.clone();
        let mut poll = StatePoll::default();
        let mut last_user = String::new();
        let mut last_access = self.ctx.routes.mobile_profile.issue();
        let mut ticks = interval_at(Instant::now() + POLL, POLL);
        ticks.set_missed_tick_behavior(MissedTickBehavior::Skip);
        loop {
            let permit = ChatPermit {
                profile: self.ctx.routes.mobile_profile.issue(),
                device: None,
            };
            let profile = pet_agent::user_key(&self.ctx.cfg());
            let active = self.has_clients(&profile);
            if !active || profile != last_user || !last_access.valid() {
                poll = StatePoll::default();
                last_user = profile.clone();
                last_access = permit.profile.clone();
            }
            tokio::select! {
                result=changed.changed()=>{if result.is_err(){return;}continue;}
                result=settings.changed()=>{if result.is_err(){return;}continue;}
                _=ticks.tick(),if active=>(),
            }
            self.next_call();
            let Ok(state) = self
                .chat(
                    "android:state".to_owned(),
                    "state.get",
                    poll.params(&profile),
                    &permit,
                )
                .await
            else {
                continue;
            };
            if !permit.valid()
                || changed.has_changed().unwrap_or(true)
                || !self.has_clients(&profile)
                || pet_agent::user_key(&self.ctx.cfg()) != profile
            {
                poll = StatePoll::default();
                continue;
            }
            poll.receive(self, &profile, state, &permit.profile);
        }
    }
}

impl Session {
    pub async fn hello(&self) -> Result<Value> {
        let available = self.available();
        let state = if available {
            self.call("state.get", json!({})).await?
        } else {
            json!({"mode":"profile_unavailable","characterId":null,"conversationId":null,
                "conversationTitle":"","messages":[],"conversations":[],"streamingText":"",
                "isGenerating":false,"isThinking":false})
        };
        Ok(json!({"protocolVersion":1,"profileAvailable":available,
            "desktopInstanceId":self.hub.endpoint.id,"capabilities":capabilities(&self.hub.ctx.cfg()),"state":state}))
    }

    pub async fn request(&self, payload: &Value) -> Result<Value> {
        if payload["v"] != 1
            || !valid_name(&payload["id"], 128)
            || !valid_name(&payload["method"], 80)
        {
            return Err("INVALID_REQUEST");
        }
        let method = payload["method"].as_str().ok_or("INVALID_REQUEST")?;
        let params = parameters(method, payload.get("params"))?;
        self.call(method, params).await
    }

    async fn call(&self, method: &str, mut params: Value) -> Result<Value> {
        let permit = ChatPermit {
            profile: self.hub.ctx.routes.mobile_profile.issue(),
            device: Some(self.client.permit.clone()),
        };
        if !self.available() {
            return Err("PROFILE_UNAVAILABLE");
        }
        let seq = self.hub.next_call();
        let stream = if matches!(method, "chat.send" | "chat.retry" | "tts.replay")
            && self.hub.ctx.cfg()["tts_enabled"] == true
        {
            let pending = Pending::new(self, seq)?;
            params["_stream"] = json!(pending.token());
            Some(pending)
        } else {
            None
        };
        params["_profile"] = json!(self.client.profile);
        let source = format!("android:{}", self.client.id);
        let mut settings = self.hub.ctx.settings.clone();
        let mut close = self.close.clone();
        let mut result = tokio::select! {
            biased;
            _=close.wait_for(|code|*code!=0)=>return Err("UNAVAILABLE"),
            _=settings.wait_for(|cfg|!permit.valid()||!self.client.authorized(cfg)||self.client.profile!=pet_agent::user_key(cfg))=>return Err("PROFILE_UNAVAILABLE"),
            result=self.hub.chat(source,method,params,&permit)=>result?,
        };
        if !permit.valid() || !self.available() {
            return Err("PROFILE_UNAVAILABLE");
        }
        if result["accepted"] == true && self.hub.ctx.cfg()["tts_enabled"] == true {
            if let Some(track) = stream {
                track.accept();
            }
        }
        if let Some(row) = result.as_object_mut() {
            row.retain(|key, _| !key.starts_with('_'));
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn remote_input_is_strictly_scoped() {
        let data = json!({"text":" test ","origin":"plugin","attachments":[1],"tools":[2],"_stream":"guest","_profile":"other"});
        assert_eq!(
            parameters("chat.send", Some(&data)),
            Ok(json!({"text":"test"}))
        );
        assert_eq!(
            parameters("chat.retry", Some(&json!({"_stream":"x","mid":3}))),
            Ok(json!({"mid":3}))
        );
        assert_eq!(parameters("configure", None), Err("METHOD_NOT_FOUND"));
        assert_eq!(
            parameters("history.list", Some(&Value::Null)),
            Err("INVALID_PARAMS")
        );
        assert_eq!(
            parameters("chat.send", Some(&json!({"text":"文".repeat(5600)}))),
            Err("INVALID_TEXT")
        );
        let caps = capabilities(
            &json!({"llm_web_search_enabled":true,"tts_enabled":true,"companion_tts_last_error":"secret"}),
        );
        assert_eq!(caps["ttsStatus"], "recent_failure");
        assert_eq!(caps["webSearch"], false);
        assert!(!caps.to_string().contains("secret"));
    }
}
