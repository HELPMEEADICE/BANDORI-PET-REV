use super::*;
use chrono::{Local, NaiveDateTime, TimeZone};

fn timestamp(value: &str) -> i64 {
    NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S")
        .ok()
        .and_then(|d| Local.from_local_datetime(&d).earliest())
        .map_or(0, |d| d.timestamp_millis())
}
fn number(v: &Value) -> Option<i64> {
    v.as_i64().or_else(|| v.as_str()?.parse().ok())
}

fn public_message(c: &Conversation, m: &Message) -> Value {
    json!({"id":m.id.to_string(),"conversationId":c.id,"role":m.role,"content":m.content,"timestamp":timestamp(&m.created_at)})
}
impl Desktop {
    fn focus_window(&mut self, character: String, seq: Option<u64>) -> Result {
        self.show()?;
        if let Some(seq) = seq {
            self.sender.focus.requested.set(Some(seq));
            self.ui.window().request_redraw();
        }
        if !character.is_empty() && self.active.key() != character {
            self.idle()?;
            self.switch(latest(&self.view.svc, &[character])?)?;
        }
        Ok(())
    }

    pub(super) fn event(&mut self, event: Event) -> Result {
        match event {
            Event::Shutdown => self.close(true)?,
            Event::Focus(character) => self.focus_window(character, None)?,
            Event::FocusRequest { character, seq } => self.focus_window(character, Some(seq))?,
            Event::Settings => {
                let new = ChatService::open(
                    &self.view.args.config,
                    &self.view.args.db,
                    &self.view.args.base_dir,
                )?;
                let changed = new.user_key() != self.view.svc.user_key();
                let had_access = flag(&self.view.cfg, "computer_use_enabled");
                if changed {
                    // Revoke before any further fallible settings/asset loads.
                    self.invalidate_editor();
                    self.avatar_click = None;
                }
                self.view.load_settings()?;
                if !flag(&self.view.cfg, "asr_enabled") {
                    self.cancel_dictation();
                }
                if !changed && had_access != flag(&self.view.cfg, "computer_use_enabled") {
                    // A send queued before enabling the feature has no grant.
                    self.invalidate_editor();
                }
                self.view.svc = new;
                self.settings();
                if changed {
                    self.stop();
                    self.stop_audio();
                    self.companion = Default::default();
                    self.reply = None;
                    self.sender.computer.replace(None);
                    self.partial = None;
                    self.submitted = None;
                    self.remote = false;
                    self.ui.set_busy(false);
                    self.dismiss();
                    self.files.clear();
                    self.ui.set_draft("".into());
                    self.update_files();
                    self.rows.set_vec(vec![]);
                    self.ui.set_sidebar_items(model(vec![]));
                    self.messages.clear();
                    self.sidebar.clear();
                    self.history_pending = false;
                    self.active = latest(&self.view.svc, &self.active.members)?;
                    self.switch(self.active.clone())?;
                } else {
                    if self.reply.is_none() {
                        self.reload(PAGE_SIZE.max(self.messages.len()))?
                    }
                    self.sidebar()?;
                }
                if !self.visible && !flag(&self.view.cfg, "companion_enabled") {
                    self.close(true)?;
                }
            }
            Event::History(data) => {
                if !self.active.is_group()
                    && data["user_key"] == self.active.user_key
                    && data["character"] == self.active.members[0]
                    && number(&data["conv_id"]) == self.active.id.parse().ok()
                {
                    self.history_pending = true
                } else if self.reply.is_none() {
                    self.sidebar()?
                }
            }
            Event::Poke(v) => {
                let c = v["character"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(&self.active.members[0])
                    .to_owned();
                if self.active.members.contains(&c) {
                    if v["direction"] == "to_user" {
                        self.poke_effect()
                    } else if v["source"] != "chat" {
                        self.poke(&c)?
                    }
                }
            }
            Event::PluginTools(specs) => self.plugin_tools = specs,
            Event::ToolResult { request, result } => self.tool_result(request, result),
            Event::Contributions(v) => {
                self.plugins = v.as_array().cloned().unwrap_or_default();
                self.ui.set_actions(model(
                    self.plugins
                        .iter()
                        .map(|p| {
                            let spec = &p["spec"];
                            ListEntry {
                                enabled: spec["enabled"].as_bool().unwrap_or(true),
                                detail: string(&spec["label"]).into(),
                                ..item(spec["glyph"].as_str().unwrap_or("…"))
                            }
                        })
                        .collect(),
                ));
            }
            Event::Request {
                id,
                source,
                method,
                params,
            } => {
                let result = self.request(&source, &method, &params);
                self.host.respond(id, result)?;
            }
            Event::Compact { .. } | Event::PeerPosition(_) => {}
        }
        Ok(())
    }
    pub(super) fn snapshot(&self) -> Result<Value> {
        self.mobile_snapshot(None)
    }
    fn mobile_snapshot(&self, validator: Option<&Value>) -> Result<Value> {
        mobile_snapshot(
            &self.view.svc,
            &self.active,
            self.reply.is_some(),
            self.partial.as_ref(),
            validator,
        )
    }
    fn request(&mut self, source: &str, method: &str, p: &Value) -> Result<Value> {
        let text = string(&p["text"]).trim();
        if source == "plugin" {
            return match method {
                "chat.info" => Ok(
                    json!({"character":self.active.members[0],"group":self.active.members,"busy":self.reply.is_some()}),
                ),
                "chat.interrupt" => {
                    self.stop();
                    Ok(json!({"ok":true}))
                }
                "chat.message.local" => {
                    self.idle()?;
                    let m = Message {
                        role: "assistant".into(),
                        character: self.active.members[0].clone(),
                        content: text.to_owned(),
                        ..Default::default()
                    };
                    self.rows.push(self.live_line(&m, false));
                    self.messages.push(m);
                    Ok(json!({"ok":true}))
                }
                "chat.send" if !text.is_empty() => {
                    self.send(
                        Draft {
                            body: text.into(),
                            ..Default::default()
                        },
                        Submission::External,
                    )?;
                    Ok(json!({"ok":true,"queued":true}))
                }
                _ => Err("METHOD_NOT_FOUND".into()),
            };
        }
        if !source.starts_with("android:")
            || p["_profile"] != self.view.svc.user_key()
            || self.view.svc.settings().is_err()
        {
            return Err("PROFILE_UNAVAILABLE".into());
        }
        if self.reply.is_some() && matches!(method, "chat.new" | "chat.select" | "chat.send") {
            return Err("BUSY".into());
        }
        let character = string(&p["characterId"]);
        match method {
            "state.get" => {
                self.mobile_snapshot((source == "android:state").then_some(&p["_ifRevision"]))
            }
            "history.list" => {
                let offset = number(&p["offset"]).unwrap_or(0).max(0) as usize;
                let limit = number(&p["limit"]).unwrap_or(50).clamp(1, 50) as usize;
                let list = self
                    .view
                    .svc
                    .companion_conversations()?
                    .into_iter()
                    .filter(|c| character.is_empty() || c["characterId"] == character)
                    .skip(offset)
                    .take(limit)
                    .collect::<Vec<_>>();
                Ok(
                    json!({"items":list,"nextOffset":(list.len()==limit).then_some(offset.saturating_add(limit))}),
                )
            }
            "history.messages" | "chat.select" => {
                let id = number(&p["conversationId"])
                    .ok_or("INVALID_PARAMS")?
                    .to_string();
                let conv = self
                    .view
                    .svc
                    .private_conversations()?
                    .into_iter()
                    .find(|c| c.id == id)
                    .ok_or("NOT_FOUND")?;
                if method == "chat.select" {
                    self.switch(conv)?;
                    return self.snapshot();
                }
                let limit = number(&p["limit"]).unwrap_or(100).clamp(1, 100) as usize;
                let items = self
                    .view
                    .svc
                    .history(&conv, number(&p["beforeMessageId"]), limit)?
                    .iter()
                    .map(|m| public_message(&conv, m))
                    .collect::<Vec<_>>();
                Ok(json!({"items":items}))
            }
            "chat.new" => {
                if !self.view.characters().iter().any(|c| c == character) {
                    return Err("INVALID_CHARACTER".into());
                }
                self.switch(self.view.svc.new_conversation(&[character.into()])?)?;
                self.snapshot()
            }
            "chat.send" => {
                if self.active.is_group() {
                    return Err("GROUP_UNSUPPORTED".into());
                }
                if text.is_empty() || text.len() > 16384 {
                    return Err("INVALID_TEXT".into());
                }
                self.companion_start(source, p)?;
                let job = self.view.svc.send_remote(&self.active, text.into());
                self.start(job, None, true);
                Ok(json!({"accepted":true}))
            }
            "chat.stop" => {
                if self.active.is_group() {
                    return Err("GROUP_UNSUPPORTED".into());
                }
                let busy = self.reply.is_some();
                self.stop();
                Ok(json!({"stopped":busy}))
            }
            _ => self.companion_request(source, method, p),
        }
    }
}

/// Conditional results only travel to the local authenticated state poller.
/// All device-initiated state queries still receive a complete public state.
fn mobile_snapshot(
    service: &ChatService,
    active: &Conversation,
    busy: bool,
    partial: Option<&Message>,
    validator: Option<&Value>,
) -> Result<Value> {
    let group = active.is_group();
    let partial = partial.filter(|_| busy && !group);
    let stream = partial.map_or("", |m| m.content.as_str());
    let thinking = stream.is_empty() && partial.is_some_and(|m| !m.reasoning.is_empty());
    // Take the revision before reading, so a concurrent commit triggers a
    // refresh even if a summary was already read from the earlier snapshot.
    let revision = if let Some(previous) = validator {
        let stamp = json!([
            service.companion_revision()?,
            active.id,
            group,
            busy,
            thinking
        ]);
        if *previous == stamp {
            // Streaming deltas can arrive between DB writes.
            return Ok(json!({"_unchanged":true, "streamingText":stream}));
        }
        Some(stamp)
    } else {
        None
    };
    let conversations = service
        .companion_conversations()?
        .into_iter()
        .take(50)
        .collect::<Vec<_>>();
    let mut state = if group {
        json!({"mode":"group_unavailable","characterId":null,"conversationId":null,
            "conversationTitle":"","messages":[],"conversations":conversations,"streamingText":"",
            "isGenerating":busy,"isThinking":false})
    } else {
        let messages = service
            .history(active, None, 100)?
            .iter()
            .map(|m| public_message(active, m))
            .collect::<Vec<_>>();
        let title = conversations
            .iter()
            .find(|s| s["id"] == active.id)
            .map(|s| string(&s["title"]))
            .unwrap_or("");
        json!({"mode":"private","characterId":active.members[0],"conversationId":active.id,
            "conversationTitle":title,"messages":messages,"conversations":conversations,"streamingText":stream,
            "isGenerating":busy,"isThinking":thinking})
    };
    if let Some(stamp) = revision {
        state["_revision"] = stamp;
    }
    Ok(state)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn companion_snapshot_exposes_private_histories_only_and_clears_completed_text() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.json");
        std::fs::write(
            &config,
            r#"{"user_name":"alpha","llm_api_key":"private-fixture"}"#,
        )
        .unwrap();
        let service = ChatService::open(&config, &dir.path().join("data.db"), dir.path()).unwrap();
        let a = service.new_conversation(&["a".into()]).unwrap();
        let b = service.new_conversation(&["b".into()]).unwrap();
        let group = service.new_conversation(&["a".into(), "b".into()]).unwrap();
        service.save_external_reply(&a, "complete").unwrap();
        service.save_external_reply(&b, "message").unwrap();
        let partial = Message {
            content: "complete".into(),
            reasoning: "internal-only".into(),
            ..Default::default()
        };
        let state = mobile_snapshot(&service, &a, false, Some(&partial), None).unwrap();
        assert_eq!(state["mode"], "private");
        assert_eq!(state["messages"][0]["content"], "complete");
        assert_eq!(state["isGenerating"], false);
        assert_eq!(state["streamingText"], "");
        assert!(state.get("_revision").is_none());
        let rows = state["conversations"].as_array().unwrap();
        assert_eq!(rows.len(), 2);
        for id in [&a.id, &b.id] {
            assert!(rows.iter().any(|row| row["id"] == **id));
        }
        assert!(!state.to_string().contains("private-fixture"));
        assert!(!state.to_string().contains("internal-only"));
        let state = mobile_snapshot(&service, &group, true, Some(&partial), None).unwrap();
        assert_eq!(state["mode"], "group_unavailable");
        assert_eq!(state["streamingText"], "");
        assert_eq!(state["messages"], json!([]));
        assert!(state["characterId"].is_null() && state["conversationId"].is_null());
        assert!(state.get("group").is_none());
        assert!(!state.to_string().contains(&group.id));
    }

    #[test]
    fn companion_poll_skips_unchanged_history_but_observes_stream_and_database_writes() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("config.json");
        let db = dir.path().join("chat.db");
        let service = ChatService::open(&config, &db, dir.path()).unwrap();
        let active = service.new_conversation(&["a".into()]).unwrap();
        let writer = ChatService::open(&config, &db, dir.path()).unwrap();
        let poll = |stamp: &Value, text: &str| {
            let partial = Message {
                content: text.into(),
                ..Default::default()
            };
            mobile_snapshot(&service, &active, true, Some(&partial), Some(stamp)).unwrap()
        };
        let first = poll(&Value::Null, "one");
        assert!(first["_revision"].is_array());
        let same = poll(&first["_revision"], "one");
        assert_eq!(same, json!({"_unchanged":true,"streamingText":"one"}));
        let delta = poll(&first["_revision"], "two");
        assert_eq!(delta, json!({"_unchanged":true,"streamingText":"two"}));
        writer
            .save_external_reply(&active, "other connection")
            .unwrap();
        let external = poll(&first["_revision"], "");
        assert_ne!(external["_revision"], first["_revision"]);
        assert_eq!(external["messages"][0]["content"], "other connection");
        service
            .save_external_reply(&active, "same connection")
            .unwrap();
        let local = poll(&external["_revision"], "");
        assert_ne!(local["_revision"], external["_revision"]);
        assert_eq!(local["messages"][1]["content"], "same connection");
        let current = service.companion_revision().unwrap();
        drop(service);
        let reopened = ChatService::open(&config, &db, dir.path()).unwrap();
        assert_ne!(reopened.companion_revision().unwrap()[0], current[0]);
    }

    #[test]
    fn companion_messages_do_not_expose_private_metadata() {
        let m = Message {
            id: 3,
            content: "ok".into(),
            reasoning: "hidden".into(),
            attachments: vec![json!({"path":"private"})],
            tool_trace: json!({"api":"internal"}),
            ..Default::default()
        };
        let c = Conversation {
            id: "7".into(),
            user_key: "private".into(),
            ..Default::default()
        };
        assert_eq!(
            public_message(&c, &m),
            json!({"id":"3","conversationId":"7","role":"","content":"ok","timestamp":0})
        );
    }
}
