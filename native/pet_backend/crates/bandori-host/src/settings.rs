use crate::{children::Kind, paths::nonce, runtime::Runtime};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};

impl Runtime {
    pub fn open_settings(&mut self, wizard: bool, costumes: Option<&str>) -> Result<()> {
        if self.children.find(&Kind::Settings).is_some() {
            return match costumes {
                Some(c) => self.publish(&format!("SHOW_COSTUMES\t{c}")),
                None => self.publish("FOCUS_SETTINGS"),
            };
        }
        let mut cmd = self.install.settings_command()?;
        if let Some(host) = &self.plugins {
            cmd.envs(host.component_env());
        }
        let enabled = pet_platform::auto_start_enabled(&std::env::current_exe()?);
        cmd.env("BANDORI_STARTUP_ENABLED", if enabled { "1" } else { "0" });
        let cfg = &self.config.value;
        let peer = format!("owned-settings-{}", nonce()?);
        let flag = if wizard { "1" } else { "0" };
        cmd.arg("--peer-id")
            .arg(&peer)
            .arg("--character")
            .arg(costumes.unwrap_or_else(|| cfg["character"].as_str().unwrap_or_default()))
            .arg("--costume")
            .arg(cfg["costume"].as_str().unwrap_or_default())
            .arg("--fps")
            .arg(cfg["fps"].as_i64().unwrap_or(120).to_string())
            .arg("--opacity")
            .arg(cfg["opacity"].as_f64().unwrap_or(1.0).to_string())
            .arg("--vsync")
            .arg(if cfg["vsync"] == false { "0" } else { "1" })
            .arg("--show-launch")
            .arg(flag)
            .arg("--start-on-costumes")
            .arg(if costumes.is_some() { "1" } else { "0" })
            .arg("--first-run-wizard")
            .arg(flag)
            .arg("--receipt-stdin")
            .env("BANDORI_RUNTIME_API", "1");
        self.windows.settings_owner = Some(self.children.spawn(Kind::Settings, cmd)?);
        self.settings_peer = peer;
        self.wizard = wizard;
        self.launched = false;
        Ok(())
    }
    pub fn receipt(&self, line: &str) -> Result<()> {
        if line.is_empty() {
            return Ok(());
        }
        if let Some(id) = self.children.find(&Kind::Settings) {
            if let Err(e) = self.children.all[&id].send(line.to_owned()) {
                tracing::warn!(%e,"settings pipe unavailable")
            }
        }
        ensure!(
            self.router
                .publish(line, "", line.starts_with("SCREEN_STATUS\t"))?,
            "settings reply failed"
        );
        Ok(())
    }
    pub fn shared_settings(&mut self, peer: &str, kind: &str, raw: &str) -> Result<()> {
        // A visible peer ID is an address, never an authorization token.
        if kind == "SETTINGS_DRAINED" {
            return self.settings_line(peer, kind, raw);
        }
        if kind == "SETTINGS" && !peer.starts_with("owned-settings-") {
            // Native chat commits these fields under AppConfigTransaction
            // before signalling. An untrusted shared-ring sender can request
            // a refresh, never supply reminder text or replace newer values.
            let field = |k: &str| {
                matches!(
                    k,
                    "alarms"
                        | "pomodoros"
                        | "llm_show_reasoning"
                        | "llm_web_search_enabled"
                        | "llm_custom_system_prompt_enabled"
                )
            };
            let update: Value = serde_json::from_str(raw)?;
            let notify = match &update {
                Value::Array(keys) => {
                    !keys.is_empty() && keys.iter().all(|k| k.as_str().is_some_and(field))
                }
                Value::Object(values) => !values.is_empty() && values.keys().all(|k| field(k)),
                _ => false,
            };
            if notify {
                let changes = self.config.reload()?;
                if changes != json!({}) {
                    self.committed(changes, false, peer)?;
                }
                return Ok(());
            }
            return self.submit_settings(peer, raw, false, true);
        }
        Ok(())
    }
    pub fn settings_line(&mut self, peer: &str, kind: &str, raw: &str) -> Result<()> {
        let owned = !self.settings_peer.is_empty() && peer == self.settings_peer;
        if !owned && (kind != "SETTINGS" || peer.starts_with("owned-settings-")) {
            return Ok(());
        }
        match kind {
            "SETTINGS_DRAINED" => {
                self.settings_peer.clear();
                if self.wizard && !self.launched {
                    self.stop()
                }
                self.wizard = false;
            }
            "SCREEN_SETTINGS_QUERY" => {
                if raw == "status" {
                    self.receipt(&self.status)?
                } else if let Some((_, line)) = self.receipts.iter().find(|(op, _)| op == raw) {
                    self.receipt(line)?
                }
            }
            "SETTINGS" => self.submit_settings(peer, raw, owned, false)?,
            "MODEL" => {
                let mut parts = raw.split('\t');
                let c = parts.next().context("missing character")?;
                let s = parts.next().context("missing costume")?;
                if !c.is_empty()
                    && !s.is_empty()
                    && !self
                        .roles
                        .iter()
                        .any(|r| r.model.character == c && r.model.costume == s)
                {
                    self.models.scan(&self.install.root, &self.install.data)?;
                    self.apply(
                        self.models.switch(&self.config.value, c, s)?,
                        None,
                        false,
                        peer,
                    )?;
                }
            }
            "LAUNCH" => {
                self.reload_pets()?;
                self.launched = !self.roles.is_empty();
            }
            "EXIT" => self.stop(),
            _ => bail!("invalid settings command"),
        }
        Ok(())
    }

    pub fn legacy_settings(&mut self, raw: &str) -> Result<()> {
        self.submit_settings(&self.settings_peer.clone(), raw, true, true)
    }

    fn screen_feedback(&mut self, operation: &str, code: &str) -> Result<()> {
        self.bridge.screen_op = operation.to_owned();
        self.bridge.screen_revision += 1;
        let next_at = self
            .status
            .split_once('\t')
            .and_then(|(_, s)| serde_json::from_str::<Value>(s).ok())
            .and_then(|s| s["next_at"].as_str().map(str::to_owned))
            .unwrap_or_default();
        self.status = format!(
            "SCREEN_STATUS\t{}",
            json!({"epoch":self.epoch,"request":self.sequence,"revision":self.bridge.screen_revision,
                "operation":operation,"code":code,"next_at":next_at})
        );
        self.receipt(&self.status)
    }

    fn submit_settings(&mut self, peer: &str, raw: &str, owned: bool, legacy: bool) -> Result<()> {
        let mut payload: Value = serde_json::from_str(raw)?;
        let obj = payload.as_object_mut().context("invalid settings")?;
        let test = obj.remove("screen_awareness_test_requested") == Some(Value::Bool(true));
        let operation = obj.remove("screen_settings_operation").unwrap_or(json!(""));
        let op = operation.as_str().context("invalid operation")?;
        ensure!(
            op.len() <= 160 && op.is_ascii() && !op.contains(['\r', '\n']),
            "invalid operation"
        );
        if let Some((_, line)) = self.receipts.iter().find(|(id, _)| id == op) {
            return self.receipt(line);
        }
        let import = op.starts_with("import:");
        let result = (|| {
            ensure!(
                crate::config::exact_integers(raw.as_bytes()),
                "integer out of range"
            );
            ensure!(
                !test || !op.is_empty(),
                "screen test requires an operation id"
            );
            ensure!(
                !obj.contains_key("wayland_hyprland_global_pointer_allowed"),
                "consent must be submitted via the private settings patch"
            );
            if legacy && !import && owned {
                // The former line-based settings owner accepted the receiver
                // selection, never account credentials or prompt overrides.
                obj.retain(|key, _| {
                    !key.starts_with("llm_")
                        || matches!(
                            key.as_str(),
                            "llm_api_url" | "llm_aux_api_url" | "llm_model_id" | "llm_aux_model_id"
                        )
                });
            }
            if import {
                let (stamp, nonce) = op[7..].split_once(':').context("invalid import")?;
                let order = (stamp.parse::<u64>()?, nonce.to_string());
                ensure!(
                    owned
                        && !test
                        && !nonce.is_empty()
                        && order > self.last_import
                        && stamp.len() <= 20
                        && stamp.bytes().all(|b| b.is_ascii_digit())
                        && pet_platform::monotonic_ns()
                            .is_some_and(|now| order.0 > 0 && order.0 <= now),
                    "invalid import order"
                );
                self.last_import = order;
            }
            if !owned {
                ensure!(
                    op.is_empty()
                        && !test
                        && obj.keys().all(|key| matches!(
                            key.as_str(),
                            "models"
                                | "drag_locked"
                                | "character"
                                | "costume"
                                | "pet_mode"
                                | "fps"
                                | "hide_live2d_model"
                                | "opacity"
                                | "compact_ai_window_enabled"
                                | "compact_ai_window_auto_hide"
                                | "compact_ai_window_show_on_hover"
                                | "ai_event_overlay_enabled"
                        )),
                    "unauthorized settings"
                )
            }
            for transient in ["reset_pet_positions", "compact_ai_window_reset_position"] {
                if obj.remove(transient) == Some(json!(true)) {
                    self.sync_windows(&json!({(transient):true}))?
                }
            }
            if !import {
                self.check_selection(obj)?;
            }
            // Only the inherited settings channel can change the OS login entry.
            // A regular config reload must never enable it as a side effect.
            let mut registration = None;
            if owned {
                if let Some(enabled) = obj.get("auto_start").and_then(Value::as_bool) {
                    let exe = std::env::current_exe()?;
                    let previous = pet_platform::auto_start_enabled(&exe);
                    if previous != enabled {
                        pet_platform::set_auto_start(&exe, enabled)?;
                        registration = Some((exe, previous));
                    }
                }
            }
            let (delta, accepted) =
                match self.commit_client(Value::Object(std::mem::take(obj)), None, import) {
                    Ok(update) => update,
                    Err(e) => {
                        if let Some((exe, previous)) = registration {
                            if let Err(error) = pet_platform::set_auto_start(&exe, previous) {
                                tracing::error!(%error,"failed to roll back login setting");
                            }
                        }
                        return Err(e);
                    }
                };
            self.committed_settings(delta, accepted, import, peer);
            Ok(())
        })();
        if !op.is_empty() {
            self.sequence += 1;
            let rejected = import
                && result.as_ref().is_err_and(|e| {
                    !e.is::<std::io::Error>() && !e.is::<pet_config::ConfigError>()
                });
            let mut ack = json!({"operation":op,"accepted":result.is_ok(),"epoch":self.epoch,"sequence":self.sequence});
            if result.is_err() {
                ack["reason"] = json!(if rejected { "rejected" } else { "save_failed" });
            }
            let line = format!("SCREEN_SETTINGS_ACK\t{ack}");
            if self.receipts.len() >= 128 {
                self.receipts.pop_front();
            }
            self.receipts.push_back((op.into(), line.clone()));
            if !rejected && result.is_err() {
                self.screen_feedback(op, "save_failed")?;
            }
            self.receipt(&line)?;
            if result.is_ok() {
                // An ACK confirms disk persistence. A busy or disconnected
                // testing service must not make a successful save look lost.
                let code = if !test {
                    "saved"
                } else if self
                    .bridge
                    .services
                    .as_ref()
                    .is_some_and(|s| s.screen_test(op.into()))
                {
                    "processing"
                } else {
                    "busy"
                };
                self.screen_feedback(op, code)?;
            }
        }
        result
    }
}

// Methods below are reachable only through the private pipe of the current
// settings process. Neither plugin RPC nor the diagnostics observer may read
// these fields. Never include credential values in a response.
impl Runtime {
    pub fn settings_values(&mut self, keys: &Value) -> Result<Value> {
        let keys = keys.as_array().context("expected settings keys")?;
        ensure!(keys.len() <= 32, "too many settings keys");
        if self.config.changed() {
            let delta = self.config.reload()?;
            if delta != json!({}) {
                self.committed(delta, false, "")?;
            }
        }
        let mut values = serde_json::Map::new();
        for name in keys {
            let key = name.as_str().context("invalid settings key")?;
            ensure!(
                matches!(
                    key,
                    "screen_awareness_enabled"
                        | "screen_awareness_interval_minutes"
                        | "screen_awareness_character_mode"
                        | "screen_awareness_character"
                        | "screen_awareness_max_screenshot_width"
                        | "screen_awareness_model_mode"
                        | "screen_awareness_display_mode"
                        | "screen_awareness_include_process_name"
                        | "screen_awareness_include_window_title"
                        | "proactive_care_policy"
                        | "alarms"
                        | "pomodoros"
                        | "proactive_companion"
                        | "reminder_display_mode"
                        | "llm_api_url"
                        | "llm_model_id"
                        | "llm_aux_api_url"
                        | "llm_aux_model_id"
                ),
                "disallowed settings key"
            );
            values.insert(key.to_owned(), self.config.value[key].clone());
        }
        Ok(json!({"revision": self.config.revision, "values": values}))
    }

    pub fn commit_page(&mut self, patch: Value, expected: Option<&Value>) -> Result<Value> {
        let changes = patch.as_object().context("expected settings changes")?;
        self.check_selection(changes)?;
        let (delta, accepted) = self.commit_client(patch, expected, false)?;
        // A notification failure after durable replacement must not turn
        // this transaction into a rejection or an unsafe second write.
        self.committed_settings(delta, accepted, false, &self.settings_peer.clone());
        Ok(json!({"revision": self.config.revision}))
    }
}
