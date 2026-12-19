use super::*;
use std::sync::mpsc::TryRecvError;

impl Desktop {
    pub(super) fn idle(&self) -> Result {
        if self.reply.is_some() {
            return Err(self.view.tr("message_action_busy").into());
        }
        Ok(())
    }
    pub(super) fn stop(&self) {
        if let Some((cancel, _)) = &self.reply {
            cancel.cancel()
        }
    }
    pub(super) fn stop_audio(&mut self) {
        if let Some((cancel, _)) = self.voice.take() {
            cancel.cancel()
        }
        self.ui.set_recording(false);
    }
    pub(super) fn voice(&mut self) {
        if self.ui.get_recording() {
            if let Some((job, _)) = &self.voice {
                job.finish_recording()
            }
            self.ui.set_recording(false);
            self.ui.set_status(self.view.tr("asr_transcribing").into());
        } else if self.ui.get_mic_enabled() {
            self.stop_audio();
            self.voice = Some(self.view.svc.record_and_transcribe());
            self.ui.set_recording(true);
            self.ui.set_status(self.view.tr("asr_recording").into());
        }
    }
    pub(super) fn start(&mut self, job: Job<ReplyEvent>, submitted: Option<Draft>, remote: bool) {
        self.stop_audio();
        self.submitted = submitted;
        self.reply = Some(job);
        self.partial = None;
        self.remote = remote;
        self.ui.set_busy(true);
        self.ui.invoke_scroll_bottom();
        self.ui
            .set_status(self.view.tr("streaming_response_with_stop").into());
    }
    pub(super) fn send(&mut self, draft: Draft, from_editor: bool) -> Result {
        if draft.empty() {
            return Ok(());
        }
        if self.reply.is_some()
            && matches!(
                draft.body.trim().to_lowercase().as_str(),
                "@stop" | "@停止" | "@auto off" | "@自动 关闭"
            )
        {
            self.stop();
            if from_editor {
                self.ui.set_draft("".into())
            }
            return Ok(());
        }
        self.idle()?;
        let Some(payload) = self
            .host
            .before_message(json!({"text":draft.body,"attachments":draft.attachments,
            "character":self.active.members[0],"group":self.active.is_group()}))?
        else {
            return Ok(());
        };
        let text = payload["text"]
            .as_str()
            .unwrap_or(&draft.body)
            .trim()
            .to_owned();
        let files = payload["attachments"]
            .as_array()
            .unwrap_or(&draft.attachments)
            .clone();
        if text.is_empty() && files.is_empty() {
            return Ok(());
        }
        let job = self.view.svc.send(&self.active, text, files);
        self.start(job, from_editor.then_some(draft), false);
        Ok(())
    }
    fn acknowledged(&mut self) {
        if let Some(draft) = self.submitted.take() {
            // A user can begin their next draft while the worker commits the input.
            if self.ui.get_draft().as_str() == draft.body {
                self.ui.set_draft("".into())
            }
            self.files.retain(|f| !draft.attachments.contains(f));
            self.update_files();
        }
    }
    fn clear_partial(&mut self) {
        if self.partial.take().is_some() && self.rows.row_count() > self.messages.len() {
            self.rows.remove(self.messages.len());
        }
    }
    pub(super) fn publish_history(&mut self) {
        if !self.active.is_group() {
            let _ = self.host.send(&format!(
                "SCREEN_HISTORY\t{}",
                json!({"user_key":self.active.user_key,
                "character":self.active.members[0],"conv_id":self.active.id.parse::<i64>().ok()})
            ));
        }
    }
    fn receive(&mut self, e: ReplyEvent) -> Result {
        match e {
            ReplyEvent::Local { text, settings } => {
                self.acknowledged();
                if settings.is_object() {
                    self.host.send(&format!("SETTINGS\t{settings}"))?;
                    self.view.load_settings()?;
                }
                if !text.is_empty() {
                    let m = Message {
                        role: "assistant".into(),
                        character: self.active.members[0].clone(),
                        content: text,
                        ..Default::default()
                    };
                    self.rows.push(self.view.line(&m, false));
                    self.messages.push(m);
                }
            }
            ReplyEvent::UserSaved(m) => {
                self.acknowledged();
                if !self.remote {
                    let _ = self.host.notify_plugin(
                        "chat.message.sent",
                        json!({"text":m.content,"attachments":m.attachments,
                        "character":self.active.members[0],"group":self.active.is_group()}),
                    );
                }
                if let Some(idx) = self
                    .messages
                    .iter()
                    .position(|r| r.id == m.id && r.role == "user")
                {
                    self.messages.truncate(idx);
                    while self.rows.row_count() > idx {
                        self.rows.remove(idx);
                    }
                }
                self.rows.push(self.view.line(&m, false));
                self.messages.push(m);
                self.publish_history();
            }
            ReplyEvent::Started { character } => {
                self.clear_partial();
                let m = Message {
                    role: "assistant".into(),
                    character,
                    ..Default::default()
                };
                self.rows.push(self.view.line(&m, true));
                self.partial = Some(m);
            }
            ReplyEvent::Delta { text, reasoning } => {
                if let Some(m) = &mut self.partial {
                    m.content.push_str(&text);
                    m.reasoning.push_str(&reasoning);
                }
            }
            ReplyEvent::AssistantSaved(m) => {
                self.clear_partial();
                if !self.remote {
                    for action in m.tool_trace["actions"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                    {
                        if !action.contains(['\t', '\r', '\n'])
                            && !m.character.contains(['\t', '\r', '\n'])
                        {
                            let _ = self
                                .host
                                .send(&format!("ACTION\t{}\t{}", m.character, action));
                        }
                    }
                    let _=self.host.notify_plugin("chat.message.received",json!({"text":m.content,"character":m.character,"group":self.active.is_group()}));
                    if flag(&self.view.cfg, "tts_enabled") && !self.ui.get_recording() {
                        self.stop_audio();
                        self.voice = Some(self.view.svc.speak(&m.character, &m.content));
                    }
                }
                self.rows.push(self.view.line(&m, false));
                self.messages.push(m);
                self.publish_history();
            }
            terminal => {
                self.clear_partial();
                self.reply = None;
                self.submitted = None;
                self.remote = false;
                self.ui.set_busy(false);
                self.ui.set_status(match terminal {
                    ReplyEvent::Error(e) => e.into(),
                    ReplyEvent::Cancelled => self.view.tr("response_interrupted").into(),
                    _ => self.view.ready(),
                });
                self.sidebar()?;
            }
        }
        Ok(())
    }
    pub(super) fn collect(&mut self) -> Result {
        // Bound the amount of work per tick. Repaint only the last, live bubble.
        let mut dirty = false;
        for _ in 0..256 {
            let Some((_, rx)) = &self.reply else { break };
            let event = match rx.try_recv() {
                Ok(e) => e,
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => ReplyEvent::Error("回复任务意外结束".into()),
            };
            dirty |= matches!(event, ReplyEvent::Delta { .. });
            self.receive(event)?;
        }
        if dirty {
            if let Some(m) = &self.partial {
                self.rows
                    .set_row_data(self.messages.len(), self.view.line(m, true))
            }
        }
        while let Some((_, rx)) = &self.voice {
            match rx.try_recv() {
                Err(TryRecvError::Empty) => break,
                Ok(VoiceEvent::Transcribed(s)) => {
                    self.ui
                        .set_draft(format!("{}{s}", self.ui.get_draft()).into());
                    self.ui.set_status(self.view.tr("asr_inserted").into());
                    self.ui.invoke_focus_editor();
                }
                Ok(VoiceEvent::Recording | VoiceEvent::Playing) => {}
                end => {
                    if let Ok(VoiceEvent::Error(e)) = end {
                        self.ui.set_status(e.into())
                    }
                    self.ui.set_recording(false);
                    self.voice = None;
                }
            }
        }
        Ok(())
    }
}
