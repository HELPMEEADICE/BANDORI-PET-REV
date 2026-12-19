use super::*;
use std::sync::mpsc::TryRecvError;

fn local_submission(
    draft: &Draft,
    from_editor: bool,
    text: &str,
    files: &[serde_json::Value],
) -> bool {
    from_editor && text == draft.body.trim() && files == draft.attachments
}

impl Desktop {
    pub(super) fn idle(&self) -> Result {
        if self.reply.is_some() {
            return Err(self.view.tr("message_action_busy").into());
        }
        Ok(())
    }
    pub(super) fn stop(&mut self) {
        self.calls = None;
        if let Some((cancel, _)) = &self.reply {
            cancel.cancel()
        }
    }
    fn lips(&mut self, level: f32, form: f32) {
        if let Some(c) = &self.speaker {
            if !c.contains(['\n', '\t', '\r']) {
                let _ = self.host.send(&format!("LIP\t{c}\t{level:.3}\t{form:.3}"));
            }
        }
    }
    fn next_speech(&mut self) {
        if self.voice.is_none() {
            if let Some((name, text)) = self.speech_queue.pop_front() {
                self.voice = Some(self.view.svc.speak(&name, &text));
                self.speaker = Some(name);
            }
        }
    }
    fn read_aloud(&self) -> bool {
        flag(&self.view.cfg, "tts_enabled")
            && !self.ui.get_recording()
            && (!self.remote || self.view.cfg["companion_tts_routing"] == "both")
    }
    pub(super) fn stop_audio(&mut self) {
        self.lips(0., 0.);
        self.speaker = None;
        self.speech_input = None;
        self.speech_queue.clear();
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
        self.ui.set_suggestions(model(vec![]));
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
        if let Some(answer) = payload["_command_reply"].as_str() {
            self.submitted = from_editor.then_some(draft);
            self.acknowledged();
            if !answer.trim().is_empty() {
                let message = Message {
                    role: "assistant".into(),
                    character: self.active.members[0].clone(),
                    content: answer.to_owned(),
                    ..Default::default()
                };
                self.rows.push(self.view.line(&message, false));
                self.messages.push(message);
                self.ui.invoke_scroll_bottom();
            }
            return Ok(());
        }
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
        // Only a draft submitted here by the user can expose local computer tools.
        // Re-check after plugins have had a chance to change the outgoing payload.
        let service = self.desktop_service();
        let job = if local_submission(&draft, from_editor, &text, &files) {
            service.send_local(&self.active, text, files)
        } else {
            service.send(&self.active, text, files)
        };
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
            ReplyEvent::Poke { character, message } => {
                self.poke_effect();
                self.host.send(&format!("POKE_USER\t{}",json!({"character":character,"message":message,"direction":"to_user","source":"llm_tool"})))?;
            }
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
                if !text.is_empty() && self.read_aloud() {
                    if self.voice.is_none() {
                        if let Some(m) = &self.partial {
                            let (input, playback) = self.view.svc.speak_stream(&m.character);
                            self.speaker = Some(m.character.clone());
                            self.voice = Some(playback);
                            input.append(&m.content);
                            self.speech_input = Some(input);
                        }
                    }
                    if let Some(input) = &self.speech_input {
                        input.append(&text);
                    }
                }
                if let Some(m) = &mut self.partial {
                    m.content.push_str(&text);
                    m.reasoning.push_str(&reasoning);
                }
            }
            ReplyEvent::AssistantSaved(m) => {
                if self.remote {
                    self.companion_reply(&m);
                }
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
                }
                if let Some(input) = self.speech_input.take() {
                    input.finish(&m.content);
                } else if self.read_aloud() {
                    self.speech_queue
                        .push_back((m.character.clone(), m.content.clone()));
                    self.next_speech();
                }
                self.rows.push(self.view.line(&m, false));
                self.messages.push(m);
                self.publish_history();
            }
            terminal => {
                if !matches!(terminal, ReplyEvent::Done) && self.speaker.is_some() {
                    self.stop_audio()
                }
                self.clear_partial();
                self.calls = None;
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
                Ok(VoiceEvent::Mouth { open, form, .. }) => self.lips(open, form),
                Ok(VoiceEvent::Recording | VoiceEvent::Playing) => {}
                end => {
                    if let Ok(VoiceEvent::Error(e)) = end {
                        self.ui.set_status(e.into())
                    }
                    self.ui.set_recording(false);
                    self.lips(0., 0.);
                    self.speaker = None;
                    self.voice = None;
                    self.next_speech();
                }
            }
        }
        Ok(())
    }
}

#[test]
fn local_tools_require_unmodified_editor_input() {
    let draft = Draft {
        body: " local request ".into(),
        attachments: vec![json!({"name":"a"})],
    };
    let files = &draft.attachments;
    assert!(local_submission(&draft, true, "local request", files));
    assert!(!local_submission(&draft, false, "local request", files));
    assert!(!local_submission(&draft, true, "plugin request", files));
    assert!(!local_submission(&draft, true, "local request", &[]));
    assert!(!local_submission(
        &draft,
        true,
        "local request",
        &[json!({"name":"b"})]
    ));
}
