//! Both editors keep live hypotheses outside the draft. Commit the final
//! transcript only after the worker reports success, never on a partial,
//! disconnect or cancellation, even when several events arrive in one tick.
use crate::{flag, presentation::ViewData, Result};
use chat_services::{CancelToken, VoiceEvent};
use chat_ui::{slint::SharedString, VoiceInput};
use serde_json::Value;
use std::sync::mpsc::{Receiver, TryRecvError};

pub struct Dictation {
    token: CancelToken,
    events: Receiver<VoiceEvent>,
    policy: Policy,
    status: VoiceInput,
    transcript: Option<String>,
}

struct Policy {
    original: SharedString,
    replace: bool,
    auto_send: bool,
}

pub struct Insertion {
    pub body: String,
    pub send: bool,
    pub review: bool,
}

impl Policy {
    fn new(cfg: &Value, original: SharedString) -> Self {
        Self {
            original,
            replace: cfg["asr_insert_mode"] == "replace",
            auto_send: flag(cfg, "asr_auto_send"),
        }
    }

    fn insert(&self, cfg: &Value, draft: &str, text: &str, allow_send: bool) -> Option<Insertion> {
        let text = text.trim();
        if text.is_empty() || !flag(cfg, "asr_enabled") {
            return None;
        }
        // Changes made while the engine was working take precedence. Never
        // replace those edits or automatically submit a mixed draft, command
        // or attachment. A later settings change cannot grant auto-send.
        let unchanged = draft == self.original.as_str();
        let body = if self.replace && unchanged && cfg["asr_insert_mode"] == "replace" {
            text.to_owned()
        } else {
            format!("{draft}{text}")
        };
        let send = self.auto_send
            && flag(cfg, "asr_auto_send")
            && allow_send
            && unchanged
            && draft.trim().is_empty()
            && !text.starts_with(['@', '/']);
        Some(Insertion {
            body,
            send,
            review: self.auto_send && !send,
        })
    }
}

impl Dictation {
    pub fn start(view: &ViewData, draft: SharedString) -> Self {
        Self::new(view, draft, view.svc.record_and_transcribe())
    }

    pub(crate) fn new(
        view: &ViewData,
        draft: SharedString,
        (token, events): (CancelToken, Receiver<VoiceEvent>),
    ) -> Self {
        Self {
            token,
            events,
            policy: Policy::new(&view.cfg, draft),
            status: VoiceInput {
                active: true,
                status: view.tr("asr_preparing").into(),
                ..Default::default()
            },
            transcript: None,
        }
    }

    pub fn status(&self) -> VoiceInput {
        self.status.clone()
    }

    pub fn finish(&mut self, view: &ViewData) {
        if self.status.recording {
            self.token.finish_recording();
            self.transcribing(view);
        }
    }

    fn transcribing(&mut self, view: &ViewData) {
        self.status.recording = false;
        self.status.status = view.tr("asr_transcribing").into();
    }

    // Only the terminal event returns a result. Re-check the active profile
    // on disk in case the settings notification hasn't reached this window.
    pub fn poll(
        &mut self,
        view: &ViewData,
        draft: &str,
        allow_send: bool,
    ) -> Option<Result<Option<Insertion>>> {
        loop {
            match self.events.try_recv() {
                Err(TryRecvError::Empty) => return None,
                Ok(VoiceEvent::Device(name)) => self.status.device = name.into(),
                Ok(VoiceEvent::Recording) => {
                    self.status.recording = true;
                    self.status.status = view.tr("asr_recording").into();
                }
                Ok(VoiceEvent::Transcribing) => self.transcribing(view),
                Ok(VoiceEvent::Partial(text)) => self.status.preview = text.into(),
                Ok(VoiceEvent::Transcribed(text)) => self.transcript = Some(text),
                Ok(VoiceEvent::Done) if !self.token.is_cancelled() => {
                    let Some(text) = self.transcript.take().filter(|s| !s.trim().is_empty()) else {
                        return Some(Err(view.tr("asr_failed").into()));
                    };
                    return Some(
                        view.svc
                            .settings()
                            .map(|cfg| self.policy.insert(&cfg, draft, &text, allow_send)),
                    );
                }
                Ok(VoiceEvent::Cancelled | VoiceEvent::Done) => return Some(Ok(None)),
                Ok(VoiceEvent::Error(e)) => return Some(Err(e)),
                _ => return Some(Err(view.tr("asr_failed").into())),
            }
        }
    }
}

impl Drop for Dictation {
    fn drop(&mut self) {
        self.token.cancel();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn insertion_respects_drafts_and_live_changes() {
        let mut cfg = json!({"asr_enabled":true, "asr_auto_send":true});
        let start = Policy::new(&cfg, "hello ".into());
        let appended = start.insert(&cfg, "hello ", " 世界 ", true).unwrap();
        assert_eq!(appended.body, "hello 世界");
        assert!(!appended.send && appended.review);
        cfg["asr_insert_mode"] = json!("replace");
        let replace = Policy::new(&cfg, "旧内容".into());
        assert_eq!(
            replace.insert(&cfg, "旧内容", "新", true).unwrap().body,
            "新"
        );
        let changed = replace.insert(&cfg, "手动修改", "新", true).unwrap();
        assert_eq!(changed.body, "手动修改新");
        assert!(!changed.send);
        assert!(replace.insert(&cfg, "旧内容", "  ", true).is_none());
        cfg["asr_enabled"] = json!(false);
        assert!(replace.insert(&cfg, "旧内容", "新", true).is_none());
    }

    #[test]
    fn auto_send_requires_an_empty_editor_and_opt_in_at_both_ends() {
        let mut cfg = json!({"asr_enabled":true, "asr_auto_send":false});
        let manual = Policy::new(&cfg, "".into());
        cfg["asr_auto_send"] = json!(true);
        assert!(!manual.insert(&cfg, "", "你好", true).unwrap().send);
        let auto = Policy::new(&cfg, "".into());
        assert!(auto.insert(&cfg, "", "你好", true).unwrap().send);
        assert!(!auto.insert(&cfg, "", "你好", false).unwrap().send);
        for text in ["@auto", " /删除"] {
            assert!(!auto.insert(&cfg, "", text, true).unwrap().send);
        }
        cfg["asr_auto_send"] = json!(false);
        assert!(!auto.insert(&cfg, "", "你好", true).unwrap().send);
    }
}
