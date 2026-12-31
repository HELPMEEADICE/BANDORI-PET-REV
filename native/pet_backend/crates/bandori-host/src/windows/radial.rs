use crate::{
    children::{Kind, Token},
    paths::nonce,
    runtime::Runtime,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    time::{Duration, Instant},
};

struct Session {
    request: u64,
    opened: bool,
    acted: bool,
    actions: Vec<String>,
}
pub(super) struct Radial {
    pub(super) id: Token,
    commands: pet_ipc::Queue,
    pending: VecDeque<String>,
    inflight: usize,
    since: Instant,
    sessions: HashMap<String, Session>,
    sequence: u64,
}
impl Radial {
    pub(super) fn opened(&self) -> Vec<String> {
        self.sessions
            .iter()
            .filter(|(_, s)| s.opened)
            .map(|(k, _)| k.clone())
            .collect()
    }
    fn enqueue(&mut self, cmd: &str, mut payload: Value) -> Result<()> {
        ensure!(self.pending.len() < 32, "radial queue busy");
        payload["version"] = json!(1);
        let line = format!("{cmd}\t{payload}");
        ensure!(line.len() <= 32768, "radial message too large");
        self.pending.push_back(line);
        Ok(())
    }
}

impl Runtime {
    pub fn menu(&mut self, character: &str, pos: Value) -> Result<()> {
        let role = self
            .roles
            .iter()
            .find(|r| r.model.character == character)
            .context("character not active")?;
        let mut items = vec![];
        for (action, glyph, color, label) in [
            ("chat", "💬", [138, 43, 226], "Chat"),
            ("costume", "👗", [220, 50, 120], "Costume"),
            ("motion", "🎬", [30, 144, 255], "Motion"),
            ("pixel", "2D", [124, 92, 210], "Pixel"),
        ] {
            if action == "pixel"
                && role.mode != "pixel"
                && ![format!("{character}.webp"), "frames.json".into()]
                    .iter()
                    .all(|p| self.install.root.join("pixels").join(p).is_file())
            {
                continue;
            }
            let label = self.windows.labels[format!("PetWindow.radial_{action}")]
                .as_str()
                .unwrap_or(label);
            items.push(
                json!({"action":action,"glyph":glyph,"color":color,"label":label,"enabled":true}),
            );
        }
        if let Some(custom) = pos["items"].as_array() {
            items = custom
                .iter()
                .filter(|i| {
                    i["action"].is_string()
                        && i["label"].is_string()
                        && i["glyph"].is_string()
                        && i["color"].as_array().is_some_and(|a| {
                            a.len() == 3 && a.iter().all(|v| v.as_u64().is_some_and(|x| x < 256))
                        })
                })
                .take(64)
                .cloned()
                .collect();
        }
        items.extend(self.bridge.radial_items.clone());
        if self.windows.radial.is_none() {
            let path = self.install.paths[0].with_file_name(format!("radial-{}.shm", nonce()?));
            let commands = pet_ipc::Queue::create(&path, 8, 32768)?;
            let mut cmd = self
                .install
                .command(&self.install.executable("bandori-radial")?);
            cmd.arg("--parent-pid")
                .arg(std::process::id().to_string())
                .arg("--commands")
                .arg(&path);
            let id = self.children.spawn(Kind::Radial, cmd)?;
            self.windows.radial = Some(Radial {
                id,
                commands,
                pending: VecDeque::new(),
                inflight: 0,
                since: Instant::now(),
                sessions: HashMap::new(),
                sequence: 0,
            });
        }
        let r = self.windows.radial.as_mut().context("radial unavailable")?;
        let mut data = pet_platform::desktop();
        for field in [
            "x",
            "y",
            "screen_name",
            "screen_geometry",
            "coordinate_space",
        ] {
            if let Some(v) = pos.get(field) {
                data[field] = v.clone()
            }
        }
        r.sequence += 1;
        data["request_id"] = json!(r.sequence);
        data["character_id"] = json!(character);
        data["locked"] = json!(self.config.value["drag_locked"] == true);
        let actions = items
            .iter()
            .filter(|i| i["enabled"] != false)
            .filter_map(|i| i["action"].as_str().map(str::to_owned))
            .collect();
        data["items"] = Value::Array(items);
        // No chat launch descriptor is passed. An ACT always returns to this
        // owner, which holds the chat instance lock and authenticated gateway.
        r.enqueue("SHOW", data)?;
        r.sessions.insert(
            character.into(),
            Session {
                request: r.sequence,
                opened: false,
                acted: false,
                actions,
            },
        );
        self.flush_radial()
    }
    fn flush_radial(&mut self) -> Result<()> {
        let Some(r) = self.windows.radial.as_mut() else {
            return Ok(());
        };
        let c = self
            .children
            .all
            .get(&r.id)
            .context("radial disconnected")?;
        if c.ready && r.inflight == 0 {
            for _ in 0..7 {
                let Some(line) = r.pending.pop_front() else {
                    break;
                };
                r.commands.publish(&line)?;
                c.send("WAKE".into())?;
                r.inflight += 1;
            }
            r.since = Instant::now();
        }
        Ok(())
    }
    pub(super) fn check_radial(&mut self) -> Result<()> {
        if let Some(r) = &self.windows.radial {
            if r.inflight > 0 && r.since.elapsed() > Duration::from_secs(10) {
                self.children.retire(r.id, Duration::ZERO);
                anyhow::bail!("radial acknowledgement timeout");
            }
        }
        Ok(())
    }
    pub(super) fn radial_sync(&mut self, locked: bool) -> Result<()> {
        if let Some(r) = &mut self.windows.radial {
            r.enqueue("SYNC", json!({"locked":locked}))?
        }
        self.flush_radial()
    }
    pub fn close_radial(&mut self) {
        if let Some(r) = &mut self.windows.radial {
            if let Some(c) = self.children.all.get(&r.id) {
                if r.commands.publish("EXIT").is_ok() {
                    let _ = c.send("WAKE".into());
                }
            }
        }
    }
    pub(super) fn radial_line(&mut self, id: Token, line: &str) -> Result<()> {
        let Some(r) = self.windows.radial.as_mut().filter(|r| r.id == id) else {
            return Ok(());
        };
        if line == "READY" {
            if let Some(child) = self.children.all.get_mut(&id) {
                child.ready = true
            }
            self.emit("window.ready", json!("radial"));
            return self.flush_radial();
        }
        if line == "ACK" && r.inflight > 0 {
            r.inflight -= 1;
            return self.flush_radial();
        }
        let Some((kind, raw)) = line.split_once('\t') else {
            return Ok(());
        };
        let data: Value = serde_json::from_str(raw)?;
        let character = data["character_id"].as_str().context("missing character")?;
        let Some(session) = r.sessions.get_mut(character) else {
            return Ok(());
        };
        if data["version"] != 1 || data["request_id"] != session.request {
            return Ok(());
        }
        match kind {
            "STATE" => session.opened = data["state"] == "OPEN",
            "LOCK" if session.opened && data["locked"].is_boolean() => {
                self.apply(json!({"drag_locked":data["locked"]}), None, false, "")?
            }
            "ACT" if session.opened && !session.acted => {
                let action = data["action"].as_str().context("missing action")?;
                ensure!(
                    session.actions.iter().any(|a| a == action),
                    "invalid radial action"
                );
                session.acted = true;
                let request = session.request;
                self.radial_action(character, request, action)?;
            }
            _ => {}
        }
        Ok(())
    }
    pub fn approved_action(&mut self, character: &str, request: u64, action: &str) -> Result<()> {
        if !self
            .windows
            .radial
            .as_ref()
            .and_then(|r| r.sessions.get(character))
            .is_some_and(|s| s.acted && s.request == request)
        {
            return Ok(());
        }
        match action {
            "chat" => self.chat(Some(character), false)?,
            "costume" => self.open_settings(false, Some(character))?,
            "motion" => self.control(character, "motion", json!({}))?,
            "pixel" => self.toggle_pixel(character)?,
            a if a.starts_with("plugin:") => {
                self.plugin_notify("radial.action", json!({"character":character,"action":a}))
            }
            _ => {}
        }
        Ok(())
    }
    pub fn dismiss_radial(&mut self, name: &str) -> Result<()> {
        if let Some(r) = &mut self.windows.radial {
            if let Some(s) = r.sessions.remove(name) {
                r.enqueue("DROP", json!({"character_id":name,"request_id":s.request}))?;
                self.flush_radial()?;
            }
        }
        Ok(())
    }
    pub fn retire_ui(&mut self, name: &str) -> Result<()> {
        self.dismiss_radial(name)?;
        if self.windows.compact.remove(name).is_some() {
            if let Some(id) = self.children.find(&Kind::Compact) {
                self.children.all[&id].send(
                    json!({"kind":"compact","character":name,"command":"close","data":{}})
                        .to_string(),
                )?;
                if self.windows.compact.is_empty() {
                    self.children.retire(id, Duration::from_secs(1));
                }
            }
        }
        Ok(())
    }
    pub fn displays_changed(&mut self) -> Result<()> {
        if let Some(r) = &mut self.windows.radial {
            if !r.sessions.is_empty() {
                r.enqueue("SCREENS", pet_platform::desktop())?;
                self.flush_radial()?;
            }
        }
        self.refresh_compact_geometry()
    }
    fn toggle_pixel(&mut self, character: &str) -> Result<()> {
        let cfg = &self.config.value;
        let mut entries = cfg["models"].as_array().cloned().unwrap_or_default();
        if entries.is_empty() && cfg["character"] == character {
            let mut m =
                json!({"character":character,"costume":cfg["costume"],"pet_mode":cfg["pet_mode"]});
            for key in [
                "window_x",
                "window_y",
                "window_placement",
                "pixel_window_x",
                "pixel_window_y",
                "pixel_window_placement",
            ] {
                m[key] = cfg[key].clone()
            }
            entries.push(m);
        }
        let m = entries
            .iter_mut()
            .find(|m| m["character"] == character)
            .context("model not configured")?;
        m["pet_mode"] = if m["pet_mode"] == "pixel" {
            json!("live2d")
        } else {
            json!("pixel")
        };
        self.apply(json!({"models":entries}), None, false, "")
    }
}
