use crate::{children::Kind, runtime::Runtime};
use anyhow::{Context, Result};
use serde_json::{json, Value};

fn logical_rect(pos: &Value) -> ([i32; 4], [i32; 2], f64) {
    let dpi = || {
        if let Some(scale) = pos["wayland_scale"].as_f64().filter(|v| *v > 0.) {
            return Some(([0, 0], scale));
        }
        let origin = pos["output_origin"].as_array().filter(|a| a.len() == 2)?;
        let scale = pos["scale"].as_f64().filter(|v| *v > 0.)?;
        let x = i32::try_from(origin[0].as_i64()?).ok()?;
        let y = i32::try_from(origin[1].as_i64()?).ok()?;
        Some(([x, y], scale))
    };
    let (origin, scale) = dpi().unwrap_or(([0, 0], 1.0));
    const DEFAULT: [i32; 4] = [100, 100, 400, 0];
    let mut rect = DEFAULT;
    for (i, field) in ["x", "y", "w", "h"].iter().enumerate() {
        let n = match pos.get(*field) {
            Some(v) => {
                let Some(n) = v
                    .as_f64()
                    .or_else(|| v.as_str()?.parse::<i64>().ok().map(|x| x as f64))
                else {
                    return (DEFAULT, origin, scale);
                };
                n.trunc()
            }
            None => DEFAULT[i] as f64,
        };
        let offset = f64::from(origin.get(i).copied().unwrap_or_default());
        rect[i] = (offset + ((n - offset) / scale).round_ties_even()).clamp(-1e6, 1e6) as i32;
    }
    (rect, origin, scale)
}

fn geometry(pos: &Value) -> Value {
    place_on_desktop(pet_platform::desktop(), pos)
}

fn place_on_desktop(mut desktop: Value, pos: &Value) -> Value {
    let (rect, origin, scale) = logical_rect(pos);
    for (field, n) in ["x", "y", "w", "h"].into_iter().zip(rect) {
        desktop[field] = json!(n);
    }
    desktop["origin"] = json!(origin);
    desktop["scale"] = json!(scale);
    if let Some(screens) = desktop["screens"].as_array() {
        // A global coordinate system (e.g. AppKit) can have the same
        // reported origin on every output. Test the pet's logical center.
        let contains = |screen: &&Value| {
            let area = &screen["geometry"];
            (0..2).all(|i| {
                let (Some(start), Some(length)) = (area[i].as_i64(), area[i + 2].as_i64()) else {
                    return false;
                };
                let center = i64::from(rect[i]) + i64::from(rect[i + 2]).div_euclid(2);
                start <= center && center < start.saturating_add(length)
            })
        };
        let same_origin =
            |s: &&Value| s["geometry"][0] == origin[0] && s["geometry"][1] == origin[1];
        if let Some(screen) = screens
            .iter()
            .find(|s| same_origin(s) && contains(s))
            .or_else(|| screens.iter().find(contains))
            .or_else(|| screens.iter().find(same_origin))
            .or_else(|| screens.first())
        {
            desktop["bounds"] = screen["bounds"].clone();
        }
    }
    desktop
}
impl Runtime {
    pub(super) fn close_compact(&mut self, name: &str) -> Result<()> {
        self.bridge.cancel_screen(name);
        self.windows.compact_idle.remove(name);
        if self.windows.compact.remove(name).is_some() {
            if let Some(id) = self.children.find(&Kind::Compact) {
                let sent = self.children.all[&id].send(
                    json!({"kind":"compact","character":name,"command":"close","data":{}})
                        .to_string(),
                );
                if self.windows.compact.is_empty() {
                    self.children.retire(id, std::time::Duration::from_secs(1));
                }
                if let Err(error) = sent {
                    tracing::warn!(%error, "failed to release compact window");
                }
            }
        }
        Ok(())
    }

    pub(super) fn release_idle_compact(&mut self) -> Result<()> {
        let now = std::time::Instant::now();
        self.windows
            .compact_idle
            .retain(|name, _| self.windows.compact.contains_key(name));
        let mut release = vec![];
        for (name, state) in &self.windows.compact {
            if self.config.value["compact_ai_window_enabled"] == true
                || state["visible"] != false
                || state["draft"] == true
                || state["busy"] == true
                || state["parked"] == true
                || self.bridge.has_screen(name)
            {
                self.windows.compact_idle.remove(name);
                continue;
            }
            let since = *self.windows.compact_idle.entry(name.clone()).or_insert(now);
            if now.duration_since(since) >= std::time::Duration::from_millis(500) {
                release.push(name.clone());
            }
        }
        for name in release {
            self.close_compact(&name)?;
        }
        Ok(())
    }

    pub(crate) fn position_compact(&mut self, name: &str) -> Result<()> {
        if let Some(state) = self.windows.compact.get(name) {
            if let Some(role) = self.roles.iter().find(|r| r.model.character == name) {
                let mut data = geometry(&self.position(&role.instance));
                data["instance"] = json!(role.instance);
                data["visible"] = json!(state["visible"] == true);
                return self.bubble(name, "position", data);
            }
        }
        Ok(())
    }
    pub fn refresh_compact_geometry(&mut self) -> Result<()> {
        for name in self.windows.compact.keys().cloned().collect::<Vec<_>>() {
            self.position_compact(&name)?;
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
            // A failed lookup during a stream must not repeat filesystem
            // probes and log messages for every token. Explicit user opens
            // retry immediately, so an installation repair takes effect.
            if self.windows.passive_chat_paused() {
                return if command == "present" {
                    Err(anyhow::anyhow!("compact unavailable"))
                } else {
                    Ok(())
                };
            }
            let cmd = Self::chat_command(&self.install, &mut self.windows, true)?;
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
            && (data.get("instance").is_none() || data["instance"] == state["instance"])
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
                self.bubble(&name, "reset_position", json!({}))?;
                self.position_compact(&name)?
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn select_work_area_by_logical_center_before_origin_or_primary() {
        let desktop = json!({"screens": [
            {"geometry": [0,0,1920,1080], "bounds": [0,28,1920,1052]},
            {"geometry": [-1440,-100,1440,900], "bounds": [-1440,-75,1440,875]}
        ]});
        let on_left = place_on_desktop(
            desktop.clone(),
            &json!({"x":-500,"y":0,"w":400,"h":800,"scale":2,"output_origin":[0,0]}),
        );
        assert_eq!(on_left["bounds"], json!([-1440, -75, 1440, 875]));
        assert_eq!(on_left["x"], -250);
        let boundary = place_on_desktop(
            desktop.clone(),
            &json!({"x":-200,"y":0,"w":400,"h":400,"scale":1,"output_origin":[-1440,-100]}),
        );
        assert_eq!(boundary["bounds"], json!([0, 28, 1920, 1052]));
        let outside = place_on_desktop(
            desktop,
            &json!({"x":-4200,"y":0,"w":400,"h":400,"scale":1,"output_origin":[-1440,-100]}),
        );
        assert_eq!(outside["bounds"], on_left["bounds"]);
    }
}
