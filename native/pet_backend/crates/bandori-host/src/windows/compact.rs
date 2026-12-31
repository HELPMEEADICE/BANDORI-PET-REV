use crate::{children::Kind, runtime::Runtime};
use anyhow::{Context, Result};
use serde_json::{json, Value};

fn geometry(pos: &Value) -> Value {
    let mut desktop = pet_platform::desktop();
    let scale = pos["wayland_scale"]
        .as_f64()
        .or_else(|| pos["scale"].as_f64())
        .filter(|v| *v > 0.0)
        .unwrap_or(1.0);
    let mut origin = [0, 0];
    if !pos["wayland_scale"].is_number() {
        for (i, n) in origin.iter_mut().enumerate() {
            *n = pos["output_origin"][i].as_i64().unwrap_or(0)
        }
    }
    for (field, default, offset) in [
        ("x", 100, origin[0]),
        ("y", 100, origin[1]),
        ("w", 400, 0),
        ("h", 0, 0),
    ] {
        let v = pos[field].as_f64().unwrap_or(default as f64);
        desktop[field] = json!(((v - offset as f64) / scale + offset as f64)
            .round_ties_even()
            .clamp(-1e6, 1e6) as i32);
    }
    desktop["origin"] = json!(origin);
    desktop["scale"] = json!(scale);
    if let Some(screens) = desktop["screens"].as_array() {
        if let Some(screen) = screens
            .iter()
            .find(|s| s["geometry"][0] == origin[0] && s["geometry"][1] == origin[1])
            .or_else(|| screens.first())
        {
            desktop["bounds"] = screen["bounds"].clone();
        }
    }
    desktop
}
impl Runtime {
    pub fn refresh_compact_geometry(&mut self) -> Result<()> {
        for name in self.windows.compact.keys().cloned().collect::<Vec<_>>() {
            if let Some(role) = self.roles.iter().find(|r| r.model.character == name) {
                let mut data = geometry(&self.position(&role.instance));
                data["instance"] = json!(role.instance);
                data["visible"] = self.windows.compact[&name]["visible"].clone();
                self.bubble(&name, "position", data)?;
            }
        }
        Ok(())
    }
    pub fn bubble(&mut self, character: &str, command: &str, data: Value) -> Result<()> {
        let r = self
            .roles
            .iter()
            .find(|r| r.model.character == character)
            .context("inactive character")?;
        let id = if let Some(id) = self.children.find(&Kind::Compact) {
            id
        } else {
            let cmd = self.chat_command(true)?;
            self.children.spawn(Kind::Compact, cmd)?
        };
        let child = &self.children.all[&id];
        let send = |command: &str, data: Value| {
            child.send(
                json!({"kind":"compact","character":character,"command":command,"data":data})
                    .to_string(),
            )
        };
        if !self
            .windows
            .compact
            .get(character)
            .is_some_and(|v| v["instance"] == r.instance)
        {
            let mut open = geometry(&self.position(&r.instance));
            open["instance"] = json!(r.instance);
            open["visible"] = json!(false);
            send("open", open)?;
            self.windows
                .compact
                .insert(character.into(), json!({"instance":r.instance}));
        }
        send(command, data)
    }
    pub(super) fn compact_reply(&mut self, msg: &Value) -> Result<()> {
        let character = msg["character"]
            .as_str()
            .context("missing compact character")?;
        if msg["command"] == "receipt" {
            self.screen_receipt(character, &msg["data"]);
            return Ok(());
        }
        let Some(state) = self.windows.compact.get_mut(character) else {
            return Ok(());
        };
        let data = &msg["data"];
        if msg["command"] == "state"
            && (!data["instance"].is_string() || data["instance"] == state["instance"])
        {
            for key in ["visible", "busy", "draft", "parked"] {
                state[key] = json!(data[key] == true)
            }
        }
        self.facts();
        Ok(())
    }
    pub fn overlay_event(&mut self, kind: &str, data: Value) -> Result<()> {
        let cfg = &self.config.value;
        if cfg["compact_ai_window_enabled"] != true
            || (kind == "AI_EVENT" && cfg["ai_event_overlay_enabled"] == false)
            || (kind == "CHAT_EVENT" && cfg["chat_integration_overlay_enabled"] == false)
        {
            return Ok(());
        }
        let target = data["character"]
            .as_str()
            .or_else(|| data["target_character"].as_str())
            .unwrap_or_default();
        let names: Vec<_> = self
            .roles
            .iter()
            .filter(|r| target.is_empty() || target == r.model.character)
            .map(|r| r.model.character.clone())
            .collect();
        for name in names {
            self.bubble(&name, "show", json!({}))?;
            self.bubble(&name, "event", data.clone())?;
        }
        Ok(())
    }
    pub(super) fn sync_compact(&mut self, patch: &Value) -> Result<()> {
        let names: Vec<_> = self
            .roles
            .iter()
            .map(|r| r.model.character.clone())
            .collect();
        for name in names {
            if patch["compact_ai_window_enabled"] == false
                && self.windows.compact.contains_key(&name)
            {
                self.bubble(&name, "hide", json!({}))?;
            } else if (patch["compact_ai_window_enabled"] == true
                || patch["compact_ai_window_auto_hide"] == false)
                && self.config.value["compact_ai_window_enabled"] == true
                && self.config.value["compact_ai_window_auto_hide"] == false
            {
                self.bubble(&name, "show", json!({}))?;
            }
            if patch["compact_ai_window_reset_position"] == true
                && self.windows.compact.contains_key(&name)
            {
                self.bubble(&name, "reset_position", json!({}))?
            }
        }
        Ok(())
    }
}
