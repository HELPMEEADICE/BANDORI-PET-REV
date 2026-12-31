//! Long-lived native chat, compact and radial IPC endpoints.
mod compact;
mod focus;
mod music;
mod radial;
use crate::{
    children::{Kind, Token},
    runtime::Runtime,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{collections::HashMap, time::Duration};

#[derive(Default)]
pub struct Windows {
    pub labels: Value,
    pub settings_owner: Option<Token>,
    radial: Option<radial::Radial>,
    radial_sequence: u64,
    pub compact: HashMap<String, Value>,
    compact_idle: HashMap<String, std::time::Instant>,
    music: music::Service,
    focus: focus::Focus,
    chat_failed: Option<std::time::Instant>,
}
impl Windows {
    fn passive_chat_paused(&self) -> bool {
        self.chat_failed
            .is_some_and(|at| at.elapsed() < Duration::from_secs(5))
    }

    pub fn opened(&self) -> Vec<String> {
        self.radial
            .as_ref()
            .map(radial::Radial::opened)
            .unwrap_or_default()
    }
}
impl Runtime {
    pub fn chat(&mut self, character: Option<&str>, headless: bool) -> Result<()> {
        let key = character
            .unwrap_or_else(|| self.config.value["character"].as_str().unwrap_or_default());
        // The old process owns the OS lock until it has exited, even if its
        // window has already disappeared. Wait for reap before a replacement.
        if let Some((&id, child)) = self.children.all.iter().find(|(_, c)| c.kind == Kind::Chat) {
            if !headless {
                self.windows.focus.request(id, child, character)?;
                if child.active() && child.pipe_closed() {
                    self.children.retire(id, Duration::from_secs(2));
                }
            }
            return Ok(());
        }
        let Some(role) = self
            .roles
            .iter()
            .find(|r| r.model.character == key)
            .or_else(|| self.roles.first())
        else {
            return self.open_settings(false, None);
        };
        let position = self.position(&role.instance);
        let mut cmd = Self::chat_command(&self.install, &mut self.windows, false)?;
        cmd.arg("--character")
            .arg(&role.model.character)
            .arg("--group-characters")
            .arg(
                json!(self
                    .roles
                    .iter()
                    .map(|r| &r.model.character)
                    .collect::<Vec<_>>())
                .to_string(),
            );
        for (field, default) in [("x", 100), ("y", 100), ("w", 400), ("h", 500)] {
            cmd.arg(format!("--pet-{field}")).arg(
                position[field]
                    .as_i64()
                    .and_then(|n| i32::try_from(n).ok())
                    .unwrap_or(default)
                    .to_string(),
            );
        }
        if headless {
            cmd.arg("--headless");
        } else if character.is_some() {
            cmd.arg("--start-private-chat");
        }
        self.children.spawn(Kind::Chat, cmd)?;
        Ok(())
    }
    fn chat_command(
        install: &crate::paths::Install,
        windows: &mut Windows,
        compact: bool,
    ) -> Result<std::process::Command> {
        let mut cmd = install.native("bandori-chat").inspect_err(|_| {
            windows.chat_failed = Some(std::time::Instant::now());
        })?;
        windows.chat_failed = None;
        let name: String = install
            .session
            .chars()
            .map(|c| {
                if c.is_alphanumeric() || "._-".contains(c) {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        let suffix = if compact { "compact.lock" } else { "lock" };
        cmd.arg(if compact { "--compact" } else { "--chat" })
            .arg("--stdio")
            .arg("--lock")
            .arg(
                install
                    .data
                    .join(".runtime")
                    .join(format!("{name}-chat.{suffix}")),
            );
        pet_speech::configure_chat_audio(&mut cmd, &install.root, install.dev);
        Ok(cmd)
    }

    pub fn child_line(&mut self, id: Token, line: &str) -> Result<()> {
        let Some(child) = self.children.all.get_mut(&id).filter(|c| c.active()) else {
            return Ok(());
        };
        let kind = child.kind.clone();
        match kind {
            Kind::Settings => {
                let (cmd, raw) = line.split_once('\t').unwrap_or((line, ""));
                match cmd {
                    "RUNTIME" => self.request(raw, Some(id)),
                    "SETTINGS" => self.legacy_settings(raw)?,
                    "MODEL" | "LAUNCH" | "EXIT" | "SCREEN_SETTINGS_QUERY" => {
                        self.settings_line(&self.settings_peer.clone(), cmd, raw)?
                    }
                    _ => {}
                }
            }
            Kind::Chat | Kind::Compact => {
                let msg: Value = serde_json::from_str(line)?;
                if msg["kind"] == "delegated"
                    && !child.ready
                    && msg["compact"] == matches!(kind, Kind::Compact)
                {
                    // The incumbent owns the window. This process must never
                    // become an authorized chat RPC endpoint during handoff.
                    self.children.retire(id, Duration::from_secs(1));
                    return Ok(());
                }
                if msg["kind"] == "ready"
                    && !child.ready
                    && msg["compact"] == matches!(kind, Kind::Compact)
                {
                    child.ready = true;
                    self.emit("window.ready", json!(kind.name()));
                    if kind == Kind::Chat {
                        self.windows.focus.ready(msg["focus_ack"] == true);
                        self.plugin_chat_refresh(id);
                    }
                } else if child.ready && msg["kind"] == "compact" && kind == Kind::Compact {
                    self.compact_reply(&msg)?;
                } else if child.ready && kind == Kind::Chat {
                    match msg["kind"].as_str() {
                        Some("focused") => self.windows.focus.acknowledge(id, &msg),
                        Some("closing") => {
                            self.windows.focus.acknowledge(id, &msg);
                            if msg["exiting"] == true {
                                self.children.retire(id, Duration::from_secs(2));
                            } else if msg["exiting"] == false {
                                self.windows.focus.reissue_if_hidden(id, child)?;
                            }
                        }
                        _ => self.gateway(id, &msg)?,
                    }
                }
            }
            Kind::Radial => self.radial_line(id, line)?,
            Kind::Music if line == "READY" => {
                child.ready = true;
                self.music_source()?
            }
            _ => {}
        }
        Ok(())
    }
    pub fn window_exited(&mut self, id: Token, child: &crate::children::Child) -> Result<()> {
        match &child.kind {
            Kind::Chat if !self.stopping => {
                if let Some(focus) = self.windows.focus.exited(id) {
                    self.chat(focus.character.as_deref(), false)?;
                }
            }
            Kind::Settings if !self.stopping && self.windows.settings_owner == Some(id) => {
                self.windows.settings_owner = None;
                self.router.settings_exited(self.settings_peer.clone())?
            }
            Kind::Compact if self.children.find(&Kind::Compact).is_none() => {
                self.windows.compact.clear();
                self.windows.compact_idle.clear();
            }
            Kind::Radial if self.windows.radial.as_ref().is_some_and(|r| r.id == id) => {
                self.windows.radial = None
            }
            Kind::Music => self.music_exited(id, child)?,
            _ => {}
        }
        Ok(())
    }
    pub fn native_event(&mut self, character: &str, evt: &Value) -> Result<()> {
        let role = self
            .roles
            .iter_mut()
            .find(|r| r.model.character == character)
            .context("unknown role")?;
        let data = &evt["data"];
        match evt["event"].as_str().unwrap_or_default() {
            "ready" | "mode" => {
                role.mode = data["pet_mode"].as_str().unwrap_or_default().to_owned();
                if evt["event"] == "ready" {
                    if let Some(child) = self.children.all.get_mut(&role.id) {
                        child.ready = true
                    }
                    self.sync_music()?;
                    if self.windows.music.current.is_some() {
                        self.music_source()?
                    }
                    if self.config.value["compact_ai_window_enabled"] == true
                        && self.config.value["compact_ai_window_auto_hide"] != true
                    {
                        self.bubble(character, "show", json!({}))?;
                    }
                }
            }
            "presentation" => {
                role.visible = data["visible"] == true;
                role.pressed = data["pressed"] == true;
            }
            "music_active" => {
                role.music = data["active"] == true;
                self.sync_music()?
            }
            "snapshot" => {
                let path = data["path"].as_str().context("missing snapshot path")?;
                ensure!(
                    self.bridge
                        .services
                        .as_ref()
                        .is_some_and(|s| s.outfit_snapshot(character, &role.instance, path)),
                    "outfit snapshot queue unavailable"
                );
                return Ok(());
            }
            "context_menu" => self.menu(character, data.clone())?,
            "hover" => {
                let reveal = self.config.value["compact_ai_window_enabled"] == true
                    && self.config.value["compact_ai_window_auto_hide"] == true
                    && self.config.value["compact_ai_window_show_on_hover"] == true;
                if self.windows.compact.contains_key(character)
                    || (reveal && data["inside"] == true)
                {
                    self.bubble(
                        character,
                        "hover",
                        json!({"inside":data["inside"],"reveal":reveal}),
                    )?;
                }
            }
            "clicked" => {
                self.plugin_notify("pet.clicked", json!({"character":character,"data":data}))
            }
            "error" => tracing::error!("pet reported rendering error"),
            _ => {}
        }
        if matches!(
            evt["event"].as_str(),
            Some("ready" | "presentation" | "mode" | "music_active")
        ) {
            self.facts()
        }
        self.emit("pet.event", evt.clone());
        Ok(())
    }
    pub fn check_windows(&mut self) -> Result<()> {
        let ready = self
            .router
            .peers()?
            .iter()
            .any(|(id, kind, _, _)| kind == "SETTINGS" && *id == self.settings_peer);
        if ready {
            if let Some(id) = self.children.find(&Kind::Settings) {
                if let Some(c) = self.children.all.get_mut(&id) {
                    c.ready = true;
                }
            }
        }
        let expired = self
            .children
            .all
            .iter()
            .filter(|(_, c)| c.overdue())
            .map(|(id, _)| *id)
            .collect::<Vec<_>>();
        for id in expired {
            if let Some(child) = self.children.all.get_mut(&id) {
                child.startup_expired = true;
                tracing::warn!(
                    id,
                    component = child.kind.name(),
                    "component startup timed out"
                );
            }
            self.children.retire(id, Duration::ZERO)
        }
        self.check_music()?;
        self.release_idle_compact()?;
        self.check_radial()?;
        Ok(())
    }
    pub fn sync_windows(&mut self, patch: &Value) -> Result<()> {
        if patch.get("music_bounce_enabled").is_some() || patch.get("hide_live2d_model").is_some() {
            self.windows.music.reset_failures();
            for r in &mut self.roles {
                r.music = true
            }
            self.sync_music()?;
        }
        if let Some(locked) = patch["drag_locked"].as_bool() {
            self.radial_sync(locked)?
        }
        if patch["companion_enabled"] == true {
            self.chat(None, true)?
        }
        if patch["reset_pet_positions"] == true {
            let desktop = pet_platform::desktop();
            for (i, r) in self.roles.iter().enumerate() {
                let pos = self.position(&r.instance);
                if let Some([x, y]) =
                    reset_position(&desktop["screens"][0], &pos, i, self.roles.len())
                {
                    self.control(&r.model.character, "position", json!({"x":x, "y":y}))?;
                } else {
                    self.control(&r.model.character, "reset", json!({}))?;
                }
            }
        }
        self.sync_compact(patch)
    }
}

fn reset_position(screen: &Value, pos: &Value, index: usize, count: usize) -> Option<[i32; 2]> {
    let area = screen["available"].as_array().filter(|a| a.len() == 4)?;
    let scale = screen["scale"].as_f64().filter(|s| *s > 0. && *s < 100.)?;
    let physical = |i: usize| Some((area[i].as_f64()? * scale).round_ties_even() as i64);
    let center = |axis: usize, size: &str, offset: f64| {
        let dim = pos[size].as_i64().filter(|s| *s > 0)?;
        let slack = (physical(axis + 2)?.checked_sub(dim)?).max(0);
        let shifted = (slack / 2).checked_add((offset * scale).round_ties_even() as i64)?;
        let coordinate = physical(axis)?.checked_add(shifted.clamp(0, slack))?;
        i32::try_from(coordinate).ok()
    };
    let offset = (index as f64 - (count as f64 - 1.) / 2.) * 48.;
    Some([center(0, "w", offset)?, center(1, "h", 0.)?])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn centers_physical_pixels_and_clips_offsets_to_work_area() {
        let screen = json!({"available":[0,40,1200,800],"scale":1.5});
        let pos = json!({"w":300,"h":600});
        assert_eq!(reset_position(&screen, &pos, 0, 2), Some([714, 360]));
        assert_eq!(reset_position(&screen, &pos, 1, 2), Some([786, 360]));
        assert_eq!(
            reset_position(&screen, &json!({"w":1790,"h":2000}), 1, 2),
            Some([10, 60])
        );
        assert!(reset_position(&screen, &json!({}), 0, 1).is_none());
        assert!(reset_position(&Value::Null, &pos, 0, 1).is_none());
    }
}
