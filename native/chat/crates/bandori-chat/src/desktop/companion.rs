//! Operations available only after the companion gateway has authenticated a
//! paired device. A speech destination is single-use and opaque to the renderer.
use super::*;
use std::sync::mpsc::TryRecvError;

#[derive(Default)]
pub(super) struct State {
    pending: Option<Origin>,
    speech: Option<Speech>,
}

struct Origin {
    user: String,
    conversation: String,
    stream: Option<String>,
}

struct Speech {
    conversation: Conversation,
    message: i64,
    stream: String,
    job: Job<Result<Vec<u8>>>,
}

impl Drop for Speech {
    fn drop(&mut self) {
        self.job.0.cancel();
    }
}

fn positive_id(value: &Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_str()?.parse().ok())
        .filter(|id| *id > 0 && *id < i64::MAX)
}

fn stream_token(params: &Value) -> Option<String> {
    params["_stream"]
        .as_str()
        .filter(|token| token.len() == 32 && token.bytes().all(|b| b.is_ascii_hexdigit()))
        .map(str::to_owned)
}

fn permitted_motion(action: &str) -> bool {
    !action.is_empty()
        && action.len() < 128
        && action
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
}

impl Desktop {
    fn companion_private(&self, source: &str, params: &Value) -> Result<Value> {
        if self.active.is_group() {
            return Err("GROUP_UNSUPPORTED".into());
        }
        let cfg = self
            .view
            .svc
            .settings()
            .map_err(|_| "PROFILE_UNAVAILABLE")?;
        if !flag(&cfg, "companion_enabled")
            || !source
                .strip_prefix("android:")
                .is_some_and(|id| !id.is_empty())
            || params["_profile"] != self.view.svc.user_key()
            || self.active.user_key != self.view.svc.user_key()
        {
            return Err("PROFILE_UNAVAILABLE".into());
        }
        Ok(cfg)
    }

    fn private_by_id(&self, id: &Value) -> Result<Conversation> {
        let id = positive_id(id)
            .ok_or("INVALID_CONVERSATION_ID")?
            .to_string();
        self.view
            .svc
            .private_conversations()
            .map_err(|_| "UNAVAILABLE")?
            .into_iter()
            .find(|conv| {
                conv.id == id && conv.user_key == self.view.svc.user_key() && !conv.is_group()
            })
            .ok_or_else(|| "NOT_FOUND".into())
    }

    pub(super) fn companion_start(&mut self, source: &str, params: &Value) -> Result {
        let cfg = self.companion_private(source, params)?;
        self.companion.speech = None;
        self.companion.pending = Some(Origin {
            user: self.active.user_key.clone(),
            conversation: self.active.id.clone(),
            stream: stream_token(params).filter(|_| flag(&cfg, "tts_enabled")),
        });
        Ok(())
    }

    pub(super) fn companion_reply(&mut self, message: &Message) {
        let Some(origin) = self.companion.pending.take() else {
            return;
        };
        let Ok(cfg) = self.view.svc.settings() else {
            return;
        };
        if origin.user != self.view.svc.user_key()
            || self.active.is_group()
            || self.active.id != origin.conversation
            || message.character != self.active.members[0]
            || message.role != "assistant"
            || !flag(&cfg, "companion_enabled")
        {
            return;
        }
        // Only model-produced motion tags saved as part of this reply can
        // animate this character. Device parameters cannot supply a command.
        if !message.character.contains(['\t', '\r', '\n']) {
            for tag in message.tool_trace["actions"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .filter(|name| permitted_motion(name))
                .take(16)
            {
                let _ = self
                    .host
                    .send(&format!("ACTION\t{}\t{tag}", message.character));
            }
        }
        if let Some(stream) = origin
            .stream
            .filter(|_| flag(&cfg, "tts_enabled") && !message.content.trim().is_empty())
        {
            self.begin_speech(self.active.clone(), message, stream);
        }
    }

    fn begin_speech(&mut self, conversation: Conversation, message: &Message, stream: String) {
        self.companion.speech = Some(Speech {
            job: self.view.svc.speech_remote_with_emotion(
                &conversation.members[0],
                &message.content,
                message.speech_emotion(),
            ),
            conversation,
            message: message.id,
            stream,
        });
    }

    pub(super) fn poll_companion(&mut self) {
        if !self.remote || self.reply.is_none() {
            self.companion.pending = None;
        }
        let Some(speech) = self.companion.speech.take() else {
            return;
        };
        if self.view.svc.user_key() != speech.conversation.user_key
            || self.active.is_group()
            || !flag(&self.view.cfg, "tts_enabled")
            || !flag(&self.view.cfg, "companion_enabled")
        {
            return;
        }
        let bytes = match speech.job.1.try_recv() {
            Err(TryRecvError::Empty) => {
                self.companion.speech = Some(speech);
                return;
            }
            Ok(Ok(bytes)) => bytes,
            _ => Vec::new(),
        };
        let Ok(cfg) = self.view.svc.settings() else {
            return;
        };
        if !flag(&cfg, "tts_enabled") || !flag(&cfg, "companion_enabled") {
            return;
        }
        // Do not deliver a clip after deletion or a change of profile.
        if !self
            .view
            .svc
            .history(&speech.conversation, speech.message.checked_add(1), 1)
            .ok()
            .and_then(|mut items| items.pop())
            .is_some_and(|m| m.id == speech.message && m.role == "assistant")
        {
            return;
        }
        let _ = self
            .host
            .companion_audio(&speech.stream, &speech.conversation.members[0], &bytes);
    }

    pub(super) fn companion_request(
        &mut self,
        source: &str,
        method: &str,
        p: &Value,
    ) -> Result<Value> {
        if !matches!(
            method,
            "chat.retry" | "history.delete_conversation" | "tts.replay"
        ) {
            return Err("METHOD_NOT_FOUND".into());
        }
        let cfg = self.companion_private(source, p)?;
        if self.reply.is_some() {
            return Err("BUSY".into());
        }
        match method {
            "chat.retry" => {
                let mut messages = self
                    .view
                    .svc
                    .history(&self.active, None, 1)
                    .map_err(|_| "UNAVAILABLE")?;
                let last = messages
                    .pop()
                    .filter(|m| m.role == "user")
                    .ok_or("NOT_RETRYABLE")?;
                self.companion_start(source, p)?;
                let job = self.view.svc.retry_remote(&self.active, last.id);
                self.start(job, None, true);
                Ok(json!({"accepted":true}))
            }
            "history.delete_conversation" => {
                let conv = self.private_by_id(&p["conversationId"])?;
                self.view
                    .svc
                    .delete_conversation(&conv)
                    .map_err(|_| "UNAVAILABLE")?;
                if self
                    .companion
                    .speech
                    .as_ref()
                    .is_some_and(|s| s.conversation.id == conv.id)
                {
                    self.companion.speech = None;
                }
                if self.active.id == conv.id {
                    let replacement = latest(&self.view.svc, &conv.members)?;
                    self.switch(replacement)?;
                } else {
                    self.sidebar()?
                }
                self.drafts.take(&target(&conv));
                let _=self.host.send(&format!("SCREEN_HISTORY\t{}",json!({
                    "character":conv.members[0],"user_key":conv.user_key,"conv_id":positive_id(&p["conversationId"])
                })));
                self.snapshot()
            }
            "tts.replay" => {
                if self.voice.is_some() || self.companion.speech.is_some() {
                    return Err("BUSY".into());
                }
                let stream = stream_token(p)
                    .filter(|_| flag(&cfg, "tts_enabled"))
                    .ok_or("TTS_UNAVAILABLE")?;
                let conv = self.private_by_id(&p["conversationId"])?;
                let id = positive_id(&p["messageId"]).ok_or("INVALID_MESSAGE")?;
                let msg = self
                    .view
                    .svc
                    .history(&conv, Some(id + 1), 1)
                    .map_err(|_| "UNAVAILABLE")?
                    .pop()
                    .filter(|m| m.id == id && m.role == "assistant" && !m.content.trim().is_empty())
                    .ok_or("INVALID_MESSAGE")?;
                self.begin_speech(conv, &msg, stream);
                Ok(json!({"accepted":true}))
            }
            _ => Err("METHOD_NOT_FOUND".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn companion_ids_must_be_exact_positive_integers() {
        assert_eq!(positive_id(&json!("12")), Some(12));
        for bad in [
            json!(0),
            json!(-1),
            json!(true),
            json!(1.2),
            json!(i64::MAX),
            json!("abc"),
        ] {
            assert_eq!(positive_id(&bad), None)
        }
    }
    #[test]
    fn companion_motions_cannot_inject_ipc_lines() {
        assert!(permitted_motion("smile_02"));
        for bad in ["", "../file", "foo\tbar", "x\r\nSHUTDOWN", "a/b", "x\\y"] {
            assert!(!permitted_motion(bad))
        }
        assert!(stream_token(&json!({"_stream":"not-issued"})).is_none());
    }
}
