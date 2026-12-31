use super::*;
use std::sync::mpsc::TryRecvError;

fn local_submission(
    draft: &Draft,
    source: Submission,
    text: &str,
    files: &[serde_json::Value],
) -> bool {
    // Automatic group chat is not an editor-authorized computer request,
    // even though the user starts it through this same text field.
    let auto = files.is_empty()
        && text
            .strip_prefix(['@', '/'])
            .and_then(|rest| rest.split_whitespace().next())
            .is_some_and(|word| word.eq_ignore_ascii_case("auto") || word == "自动");
    source == Submission::Editor && !auto && text == draft.body.trim() && files == draft.attachments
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
        if self.speaker.is_some() {
            self.stop_audio();
        }
    }
    fn playback_active(&self, playing: bool) {
        let key = self
            .speaker
            .as_ref()
            .filter(|_| playing)
            .map(|s| s.message.clone())
            .unwrap_or_default();
        self.ui.set_playing_message(key);
    }
    // Hand the highlight over to the saved bubble even if the audio queue
    // started before SQLite assigned an ID. A pending or idle job stays dark.
    pub(super) fn bind_saved_speech(&mut self, saved: &Message) {
        if let Some(speaker) = self.speaker.as_mut() {
            let playing = self.ui.get_playing_message() == speaker.message;
            speaker.message = speech_key(saved, false);
            if playing {
                self.ui.set_playing_message(speaker.message.clone());
            }
        }
    }
    fn next_speech(&mut self) {
        if self.voice.is_none() {
            if let Some((speaker, text, emotion)) = self.speech_queue.pop_front() {
                let (input, job) = self
                    .view
                    .svc
                    .speak_with_lips(&speaker.character, self.host.lip_sink(&speaker.character));
                input.finish_with_emotion(&text, &emotion);
                self.voice = Some(job);
                self.speaker = Some(speaker);
            }
        }
    }
    fn read_aloud(&self) -> bool {
        flag(&self.view.cfg, "tts_enabled")
            && !self
                .reply
                .as_ref()
                .is_some_and(|(cancel, _)| cancel.is_cancelled())
            && !self
                .sender
                .computer
                .borrow()
                .as_ref()
                .is_some_and(CancelToken::is_cancelled)
            && self.dictation.is_none()
            && (!self.remote || self.view.cfg["companion_tts_routing"] == "both")
    }
    pub(super) fn stop_audio(&mut self) {
        self.cancel_dictation();
        self.playback_active(false);
        self.speaker = None;
        self.speech_input = None;
        self.speech_queue.clear();
        if let Some((cancel, _)) = self.voice.take() {
            cancel.cancel()
        }
    }
    pub(super) fn cancel_dictation(&mut self) {
        if self.dictation.take().is_some() {
            self.ui.set_voice(Default::default());
            self.ui.set_status(self.view.ready());
        }
    }

    pub(super) fn voice(&mut self) {
        if let Some(active) = &mut self.dictation {
            active.finish(&self.view);
            self.ui.set_voice(active.status());
        } else if self.visible
            && self.ui.get_mic_enabled()
            && self.reply.is_none()
            && self.imports.is_none()
        {
            self.stop_audio();
            self.ui.set_suggestions(model(vec![]));
            self.ui.invoke_focus_editor();
            let active = Dictation::start(&self.view, self.ui.get_draft());
            self.ui.set_voice(active.status());
            self.dictation = Some(active);
        }
    }

    fn poll_dictation(&mut self) -> Result {
        let Some(active) = &mut self.dictation else {
            return Ok(());
        };
        let editor_available = matches!(self.dialog, Dialog::None) && self.popup.is_none();
        let allow_send = editor_available && self.files.is_empty() && self.imports.is_none();
        let Some(result) = active.poll(&self.view, &self.ui.get_draft(), allow_send) else {
            self.ui.set_voice(active.status());
            return Ok(());
        };
        self.cancel_dictation();
        let Some(insert) = result? else { return Ok(()) };
        if !self.visible || self.reply.is_some() {
            return Ok(());
        }
        self.ui.set_suggestions(model(vec![]));
        self.ui.set_draft(insert.body.as_str().into());
        if editor_available {
            self.ui.invoke_place_cursor(insert.body.len() as i32);
        }
        self.ui.set_status(
            self.view
                .tr(if insert.review {
                    "asr_review"
                } else {
                    "asr_inserted"
                })
                .into(),
        );
        if insert.send {
            self.send(self.draft(), Submission::Dictation)?;
        }
        Ok(())
    }
    pub(super) fn start(
        &mut self,
        job: chat_services::Reply,
        submitted: Option<Draft>,
        remote: bool,
    ) {
        self.sender.computer.replace(None);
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
    pub(super) fn send(&mut self, draft: Draft, source: Submission) -> Result {
        let owns_draft = source != Submission::External;
        if draft.empty() || (owns_draft && !self.visible) {
            return Ok(());
        }
        if self.reply.is_some()
            && matches!(
                draft.body.trim().to_lowercase().as_str(),
                "@stop" | "@停止" | "@auto off" | "@自动 关闭"
            )
        {
            self.stop();
            if owns_draft {
                self.ui.set_draft("".into())
            }
            return Ok(());
        }
        // A drop and Enter may be delivered in the same frame before Slint
        // has had a chance to disable the send button.
        if owns_draft && self.imports.is_some() {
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
            self.submitted = owns_draft.then_some(draft);
            self.acknowledged();
            if !answer.trim().is_empty() {
                let message = Message {
                    role: "assistant".into(),
                    character: self.active.members[0].clone(),
                    content: answer.to_owned(),
                    ..Default::default()
                };
                self.rows.push(self.live_line(&message, false));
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
        // If the setting is off, use the ordinary desktop path. A later
        // settings change must not elevate an already submitted request.
        let computer = local_submission(&draft, source, &text, &files)
            && flag(&self.view.cfg, "computer_use_enabled")
            && flag(&service.settings()?, "computer_use_enabled");
        let job = if computer {
            service.send_local(&self.active, text, files)
        } else {
            service.send(&self.active, text, files)
        };
        let token = computer.then(|| job.0.clone());
        self.start(job, owns_draft.then_some(draft), false);
        self.sender.computer.replace(token);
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
    // Only new, visible rows opt in. History loads use ViewData::line directly.
    pub(super) fn live_line(&self, message: &Message, streaming: bool) -> ChatLine {
        let mut line = self.view.line(message, streaming);
        line.animate_entry = self.visible && self.ui.get_following() && !self.ui.get_resizing();
        line
    }

    // Started, the first batch of text and even the final save can land in
    // one poll. Keep the same delegate (and entrance) for the whole reply.
    fn display_reply(&self, message: &Message, streaming: bool) {
        let line = self.live_line(message, streaming);
        let index = self.messages.len();
        if self.partial.is_some() && self.rows.row_count() > index {
            self.rows.set_row_data(index, line);
        } else {
            self.rows.push(line);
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
            ReplyEvent::Local { mut text, settings } => {
                self.acknowledged();
                if let Some(changed) = settings {
                    if let Err(warning) = changed.publish(|line| self.host.send(line)) {
                        if !text.is_empty() {
                            text.push('\n');
                        }
                        text.push_str(&warning);
                    }
                    self.view.load_settings()?;
                }
                if !text.is_empty() {
                    let m = Message {
                        role: "assistant".into(),
                        character: self.active.members[0].clone(),
                        content: text,
                        ..Default::default()
                    };
                    self.rows.push(self.live_line(&m, false));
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
                let mut line = self.live_line(&m, false);
                if let Some(idx) = self
                    .messages
                    .iter()
                    .position(|r| r.id == m.id && r.role == "user")
                {
                    line.animate_entry = false;
                    self.messages.truncate(idx);
                    while self.rows.row_count() > idx {
                        self.rows.remove(idx);
                    }
                }
                self.rows.push(line);
                self.messages.push(m);
                self.publish_history();
            }
            ReplyEvent::Started { character } => {
                let m = Message {
                    role: "assistant".into(),
                    character,
                    ..Default::default()
                };
                self.display_reply(&m, true);
                self.partial = Some(m);
            }
            ReplyEvent::Delta { text, reasoning } => {
                if !text.is_empty() && self.read_aloud() {
                    if self.voice.is_none() {
                        if let Some(m) = &self.partial {
                            let (input, playback) = self
                                .view
                                .svc
                                .speak_with_lips(&m.character, self.host.lip_sink(&m.character));
                            self.speaker = Some(Speaker {
                                character: m.character.clone(),
                                message: speech_key(m, true),
                            });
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
                    self.bind_saved_speech(&m);
                    input.finish_with_emotion(&m.content, m.speech_emotion());
                } else if self.read_aloud() {
                    self.speech_queue.push_back((
                        Speaker {
                            character: m.character.clone(),
                            message: speech_key(&m, false),
                        },
                        m.content.clone(),
                        m.speech_emotion().to_owned(),
                    ));
                    self.next_speech();
                }
                self.display_reply(&m, false);
                self.partial = None;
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
                self.sender.computer.replace(None);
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
                self.display_reply(m, true);
            }
        }
        while let Some((_, rx)) = &self.voice {
            let event = match rx.try_recv() {
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => VoiceEvent::Cancelled,
                Ok(event) => event,
            };
            self.voice_event(event);
        }
        self.poll_dictation()
    }
    pub(super) fn voice_event(&mut self, event: VoiceEvent) {
        match event {
            // Dictation owns its own channel, never accept text from playback.
            VoiceEvent::Device(_)
            | VoiceEvent::Recording
            | VoiceEvent::Transcribing
            | VoiceEvent::Partial(_)
            | VoiceEvent::Transcribed(_)
            | VoiceEvent::Mouth { .. } => {}
            VoiceEvent::Playing => self.playback_active(true),
            VoiceEvent::PlaybackIdle => self.playback_active(false),
            end => {
                if let VoiceEvent::Error(e) = end {
                    self.ui.set_status(e.into())
                }
                self.playback_active(false);
                self.speaker = None;
                self.voice = None;
                self.next_speech();
            }
        }
    }
}

#[test]
fn local_tools_require_unmodified_editor_input() {
    use Submission::{Dictation, Editor, External};
    let draft = Draft {
        body: " local request ".into(),
        attachments: vec![json!({"name":"a"})],
    };
    let files = &draft.attachments;
    assert!(local_submission(&draft, Editor, "local request", files));
    assert!(!local_submission(&draft, External, "local request", files));
    assert!(!local_submission(&draft, Dictation, "local request", files));
    assert!(!local_submission(&draft, Editor, "plugin request", files));
    assert!(!local_submission(&draft, Editor, "local request", &[]));
    assert!(!local_submission(
        &draft,
        Editor,
        "local request",
        &[json!({"name":"b"})]
    ));
    for command in ["@auto topic", "/AUTO on", "@自动 主题"] {
        let automatic = Draft {
            body: command.into(),
            ..Default::default()
        };
        assert!(!local_submission(&automatic, Editor, command, &[]));
    }
}
