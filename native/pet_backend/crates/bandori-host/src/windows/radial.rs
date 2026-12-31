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

const ACK_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_PENDING: usize = 256;
const SLOTS: u32 = 8;
const SLOT_SIZE: u32 = 32768;

fn valid_geometry(value: &Value) -> bool {
    serde_json::from_value::<[i32; 4]>(value.clone()).is_ok_and(|rect| rect[2] > 0 && rect[3] > 0)
}

/// Individual plugin contributions must not prevent delivery of the built-in
/// actions. Count encoded bytes, including escapes, and keep later items if
/// an earlier entry is too large for the current display snapshot.
fn add_plugin_items(data: &mut Value, plugins: &[Value]) -> Result<()> {
    if plugins.is_empty() {
        return Ok(());
    }
    data["version"] = json!(1);
    let base = "SHOW\t".len() + serde_json::to_vec(&data)?.len();
    let mut remaining = (SLOT_SIZE as usize).saturating_sub(base);
    let items = data["items"]
        .as_array_mut()
        .context("missing radial items")?;
    for plugin in plugins {
        let size = serde_json::to_vec(plugin)?.len() + usize::from(!items.is_empty());
        if let Some(rest) = remaining.checked_sub(size) {
            remaining = rest;
            items.push(plugin.clone());
        } else {
            tracing::warn!("Discarding oversized radial plugin contribution");
        }
    }
    Ok(())
}

struct Session {
    request: u64,
    opened: bool,
    closed: bool,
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
}
impl Radial {
    pub(super) fn opened(&self) -> Vec<String> {
        self.sessions
            .iter()
            .filter(|(_, s)| s.opened && !s.closed)
            .map(|(k, _)| k.clone())
            .collect()
    }
    fn enqueue(&mut self, cmd: &str, mut payload: Value) -> Result<()> {
        if matches!(cmd, "SCREENS" | "SYNC") && self.sessions.values().all(|s| s.closed) {
            return Ok(());
        }
        let replace = cmd == "SCREENS"
            && self
                .pending
                .back()
                .is_some_and(|last| last.starts_with("SCREENS\t"));
        if self.inflight == 0 && self.pending.is_empty() {
            self.since = Instant::now();
        }
        ensure!(
            replace || self.pending.len() < MAX_PENDING,
            "radial queue busy"
        );
        payload["version"] = json!(1);
        let line = format!("{cmd}\t{payload}");
        ensure!(line.len() <= SLOT_SIZE as usize, "radial message too large");
        if replace {
            self.pending.pop_back();
        }
        self.pending.push_back(line);
        Ok(())
    }
}

impl Runtime {
    pub fn menu(&mut self, character: &str, pos: Value) -> Result<()> {
        ensure!(!self.stopping, "runtime stopping");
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
                        && i.get("label").is_none_or(Value::is_string)
                        && i.get("glyph").is_none_or(Value::is_string)
                        && i.get("enabled").is_none_or(Value::is_boolean)
                        && i["color"].as_array().is_some_and(|a| {
                            a.len() == 3 && a.iter().all(|v| v.as_u64().is_some_and(|x| x < 256))
                        })
                })
                .take(64)
                .cloned()
                .collect();
        }
        ensure!(
            !items.is_empty() || !self.bridge.radial_items.is_empty(),
            "empty radial menu"
        );
        if self.windows.radial.is_none() {
            let path = self.install.paths[0].with_file_name(format!("radial-{}.shm", nonce()?));
            let commands = pet_ipc::Queue::create_temporary(&path, SLOTS, SLOT_SIZE)?;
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
            });
        }
        let r = self.windows.radial.as_mut().context("radial unavailable")?;
        let mut data = pet_platform::desktop();
        for field in ["x", "y"] {
            if pos[field]
                .as_f64()
                .is_some_and(|v| v >= i32::MIN as f64 && v <= i32::MAX as f64)
            {
                data[field] = pos[field].clone();
            }
        }
        for field in ["screen_name", "coordinate_space"] {
            if pos[field].is_string() {
                data[field] = pos[field].clone();
            }
        }
        if valid_geometry(&pos["screen_geometry"]) {
            data["screen_geometry"] = pos["screen_geometry"].clone();
        }
        let request = self
            .windows
            .radial_sequence
            .checked_add(1)
            .context("radial sequence exhausted")?;
        data["request_id"] = json!(request);
        data["character_id"] = json!(character);
        data["locked"] = json!(self.config.value["drag_locked"] == true);
        data["items"] = Value::Array(items);
        add_plugin_items(&mut data, &self.bridge.radial_items)?;
        let items = data["items"].as_array().context("missing radial items")?;
        ensure!(!items.is_empty(), "empty radial menu");
        let actions = items
            .iter()
            .filter(|i| i["enabled"] != false)
            .filter_map(|i| i["action"].as_str().map(str::to_owned))
            .collect();
        // No chat launch descriptor is passed. An ACT always returns to this
        // owner, which holds the chat instance lock and authenticated gateway.
        r.enqueue("SHOW", data)?;
        self.windows.radial_sequence = request;
        r.sessions.insert(
            character.into(),
            Session {
                request,
                opened: false,
                closed: false,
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
            .filter(|c| c.active())
            .context("radial disconnected")?;
        if c.ready {
            // Keep a slot for EXIT. A nonblocking publish can encounter a
            // reader midway through a batch. Resume at that same slot when
            // the next acknowledgement or maintenance tick arrives.
            while r.inflight < SLOTS as usize - 1 {
                let Some(line) = r.pending.front() else {
                    break;
                };
                match r.commands.try_publish(line) {
                    Ok(()) => {}
                    Err(pet_ipc::Error::InUse) => break,
                    Err(error) => return Err(error.into()),
                }
                r.pending.pop_front();
                if let Err(error) = c.send("WAKE".into()) {
                    self.children.retire(r.id, Duration::ZERO);
                    return Err(error);
                }
                r.inflight += 1;
                r.since = Instant::now();
            }
        }
        Ok(())
    }
    pub(super) fn check_radial(&mut self) -> Result<()> {
        if let Some(r) = &self.windows.radial {
            if (r.inflight > 0 || !r.pending.is_empty()) && r.since.elapsed() > ACK_TIMEOUT {
                self.children.retire(r.id, Duration::ZERO);
                anyhow::bail!("radial acknowledgement timeout");
            }
            if !r.pending.is_empty() && r.inflight < SLOTS as usize - 1 {
                self.flush_radial()?;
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
            r.pending.clear();
            r.sessions.clear();
            if let Some(c) = self.children.all.get(&r.id) {
                if r.commands.try_publish("EXIT").is_ok() {
                    let _ = c.send("WAKE".into());
                }
            }
        }
    }
    pub(super) fn radial_line(&mut self, id: Token, line: &str) -> Result<()> {
        let Some(r) = self.windows.radial.as_mut().filter(|r| r.id == id) else {
            return Ok(());
        };
        let Some(child) = self
            .children
            .all
            .get_mut(&id)
            .filter(|child| child.active())
        else {
            return Ok(());
        };
        if !child.ready {
            if line != "READY" {
                return Ok(());
            }
            child.ready = true;
            r.since = Instant::now();
            self.emit("window.ready", json!("radial"));
            return self.flush_radial();
        }
        if line == "ACK" && r.inflight > 0 {
            r.inflight -= 1;
            r.since = Instant::now();
            return self.flush_radial();
        }
        let Some((kind, raw)) = line.split_once('\t') else {
            return Ok(());
        };
        if !matches!(kind, "ACT" | "STATE" | "LOCK") {
            return Ok(());
        }
        let data: Value = serde_json::from_str(raw)?;
        let character = data["character_id"].as_str().context("missing character")?;
        let Some(session) = r.sessions.get_mut(character) else {
            return Ok(());
        };
        if session.closed
            || data["version"].as_u64() != Some(1)
            || data["request_id"].as_u64() != Some(session.request)
        {
            return Ok(());
        }
        match kind {
            "STATE" if data["state"] == "OPEN" => session.opened = true,
            "STATE" if data["state"] == "CLOSED" => session.closed = true,
            "LOCK" if session.opened && data["locked"].is_boolean() => {
                if let Err(error) =
                    self.apply(json!({"drag_locked":data["locked"]}), None, false, "")
                {
                    self.radial_sync(self.config.value["drag_locked"] == true)?;
                    return Err(error);
                }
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
        let Some(session) = self
            .windows
            .radial
            .as_mut()
            .and_then(|r| r.sessions.get_mut(character))
            .filter(|s| s.acted && s.request == request && !s.actions.is_empty())
        else {
            return Ok(());
        };
        // A delayed approval is valid after the close animation, once only.
        // An interceptor cannot enable a disabled item or add another command.
        let actions = std::mem::take(&mut session.actions);
        ensure!(
            actions.iter().any(|name| name == action),
            "unavailable radial action"
        );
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
            if let Some(request) = r.sessions.get(name).map(|s| s.request) {
                r.enqueue("DROP", json!({"character_id":name,"request_id":request}))?;
                r.sessions.remove(name);
                self.flush_radial()?;
            }
        }
        Ok(())
    }
    pub fn retire_ui(&mut self, name: &str) -> Result<()> {
        self.dismiss_radial(name)?;
        self.close_compact(name)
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn screen_bounds_are_integral_and_nonempty() {
        assert!(valid_geometry(&json!([-1920, -30, 1920, 1080])));
        for rect in [
            json!([0, 0, 1]),
            json!([0, 0, 0, 1]),
            json!([1, 2, 1, -4]),
            json!([0, 0, 1.5, 1]),
            json!([0, 0, i64::MAX, 1]),
            json!([false, 0, 1, 1]),
        ] {
            assert!(!valid_geometry(&rect));
        }
    }

    #[test]
    fn oversized_plugin_contribution_cannot_block_builtin_or_other_buttons() {
        let builtin = json!({"action":"chat"});
        let valid = json!({"action":"plugin:sample:id","glyph":"🎵","label":"\n".repeat(40)});
        let oversized = json!({"label":"\n".repeat(SLOT_SIZE as usize / 2)});
        let mut data = json!({"items":[&builtin]});
        add_plugin_items(&mut data, &[oversized, valid.clone()]).unwrap();
        assert_eq!(data["items"], json!([builtin, valid]));
        assert!(format!("SHOW\t{data}").len() <= SLOT_SIZE as usize);
    }

    #[test]
    fn only_adjacent_screen_frames_coalesce_and_failed_push_preserves_queue() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("menu.shm");
        let mut r = Radial {
            id: 1,
            commands: pet_ipc::Queue::create_temporary(&path, SLOTS, SLOT_SIZE).unwrap(),
            pending: VecDeque::new(),
            inflight: 0,
            since: Instant::now(),
            sessions: HashMap::new(),
        };
        r.enqueue("SYNC", json!({"locked":true})).unwrap();
        r.enqueue("SCREENS", json!({})).unwrap();
        assert!(r.pending.is_empty());
        r.sessions.insert(
            "anon".into(),
            Session {
                request: 1,
                opened: true,
                closed: false,
                acted: false,
                actions: vec![],
            },
        );
        for i in 0..64 {
            r.enqueue("SCREENS", json!({"index":i})).unwrap();
        }
        assert_eq!(r.pending.len(), 1);
        assert!(r.pending[0].contains("\"index\":63"));
        assert!(r
            .enqueue("SCREENS", json!({"data":"x".repeat(SLOT_SIZE as usize)}))
            .is_err());
        assert!(r.pending[0].contains("\"index\":63"));
        for locked in [false, true] {
            r.enqueue("SYNC", json!({"locked":locked})).unwrap();
        }
        r.enqueue("SCREENS", json!({})).unwrap();
        assert_eq!(r.pending.len(), 4);
        for i in r.pending.len()..MAX_PENDING {
            r.enqueue("SHOW", json!({"index":i})).unwrap();
        }
        assert!(r.enqueue("SHOW", json!({})).is_err());
        assert_eq!(r.pending.len(), MAX_PENDING);
        assert!(r.pending[1].contains("\"locked\":false"));
        assert!(r.pending[2].contains("\"locked\":true"));
    }
}
