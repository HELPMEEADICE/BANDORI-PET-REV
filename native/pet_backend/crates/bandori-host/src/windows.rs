//! Long-lived native chat, compact and radial IPC endpoints.
mod compact;
mod radial;
use crate::{
    children::{Kind, Token},
    paths::nonce,
    runtime::Runtime,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{collections::HashMap, path::PathBuf, time::Duration};

#[derive(Default)]
pub struct Windows {
    pub labels: Value,
    radial: Option<radial::Radial>,
    radial_sequence: u64,
    pub compact: HashMap<String, Value>,
    compact_idle: HashMap<String, std::time::Instant>,
    music: Option<(Token, PathBuf)>,
}
impl Windows {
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
        if let Some(id) = self.children.find(&Kind::Chat) {
            if !headless {
                self.children.all[&id].send(
                    json!({"kind":"focus","character":character.unwrap_or_default()}).to_string(),
                )?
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
        let mut cmd = self.chat_command(false)?;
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
    fn chat_command(&self, compact: bool) -> Result<std::process::Command> {
        let mut cmd = self.install.native("bandori-chat")?;
        let name: String = self
            .install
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
                self.install
                    .data
                    .join(".runtime")
                    .join(format!("{name}-chat.{suffix}")),
            );
        for (key, path) in [
            (
                "BANDORI_CHAT_SNDFILE_DLL",
                "_soundfile_data/libsndfile_x64.dll",
            ),
            (
                "BANDORI_CHAT_PORTAUDIO_DLL",
                "_sounddevice_data/portaudio-binaries/libportaudio64bit.dll",
            ),
        ] {
            cmd.env_remove(key);
            if self.install.dev && cfg!(all(windows, target_arch = "x86_64")) {
                let dll = self.install.root.join("venv/Lib/site-packages").join(path);
                if dll.is_file() && !dll.is_symlink() {
                    cmd.env(key, dll);
                }
            }
        }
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
                        self.plugin_chat_refresh(id);
                    }
                } else if child.ready && msg["kind"] == "compact" && kind == Kind::Compact {
                    self.compact_reply(&msg)?;
                } else if child.ready && kind == Kind::Chat {
                    self.gateway(id, &msg)?;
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
    pub fn window_exited(&mut self, id: Token, kind: &Kind) -> Result<()> {
        match kind {
            Kind::Settings if !self.stopping => {
                self.router.settings_exited(self.settings_peer.clone())?
            }
            Kind::Compact if self.children.find(&Kind::Compact).is_none() => {
                self.windows.compact.clear();
                self.windows.compact_idle.clear();
            }
            Kind::Radial if self.windows.radial.as_ref().is_some_and(|r| r.id == id) => {
                self.windows.radial = None
            }
            Kind::Music
                if self
                    .windows
                    .music
                    .as_ref()
                    .is_some_and(|(token, _)| *token == id) =>
            {
                if let Some((_, path)) = self.windows.music.take() {
                    pet_ipc::level::cleanup(&path)?
                }
                if !self.stopping {
                    self.music_source()?
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn music_source(&self) -> Result<()> {
        let path = self
            .windows
            .music
            .as_ref()
            .filter(|(id, _)| {
                self.children
                    .all
                    .get(id)
                    .is_some_and(|c| c.ready && c.active())
            })
            .map(|(_, p)| p);
        self.publish(&format!("NATIVE_MUSIC_SOURCE\t{}", json!({"path":path})))
    }
    fn sync_music(&mut self) -> Result<()> {
        let wanted = self.config.value["music_bounce_enabled"] == true
            && self.config.value["hide_live2d_model"] != true
            && self.roles.iter().any(|r| r.music);
        match (self.children.find(&Kind::Music), wanted) {
            (None, true) if self.windows.music.is_none() => {
                let path = self.install.paths[0].with_file_name(format!("music-{}.shm", nonce()?));
                let mut cmd = self
                    .install
                    .command(&self.install.executable("bandori-pet-native")?);
                cmd.arg("--music-service").arg(&path);
                let id = self.children.spawn(Kind::Music, cmd)?;
                self.windows.music = Some((id, path));
            }
            (Some(id), false) => {
                self.children.retire(id, Duration::from_secs(1));
                self.music_source()?
            }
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
                    if self.windows.music.is_some() {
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
            .filter(|(_, c)| {
                c.active()
                    && !c.ready
                    && c.started.elapsed() > Duration::from_secs(20)
                    && matches!(
                        c.kind,
                        Kind::Chat | Kind::Compact | Kind::Radial | Kind::Music
                    )
            })
            .map(|(id, _)| *id)
            .collect::<Vec<_>>();
        for id in expired {
            tracing::warn!(id, "component startup timed out");
            self.children.retire(id, Duration::ZERO)
        }
        self.release_idle_compact()?;
        self.check_radial()?;
        Ok(())
    }
    pub fn sync_windows(&mut self, patch: &Value) -> Result<()> {
        if patch.get("music_bounce_enabled").is_some() || patch.get("hide_live2d_model").is_some() {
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
            let d = pet_platform::desktop();
            let a = &d["screens"][0]["available"];
            let scale = d["screens"][0]["scale"].as_f64().unwrap_or(1.0);
            ensure!(a.is_array(), "desktop unavailable");
            for (i, r) in self.roles.iter().enumerate() {
                let pos = self.position(&r.instance);
                let coord = |axis: usize, size: &str, offset: f64| {
                    (a[axis].as_f64().unwrap_or(0.0) * scale
                        + ((a[axis + 2].as_f64().unwrap_or(0.0) * scale
                            - pos[size].as_f64().unwrap_or(0.0))
                            / 2.0
                            + offset * scale)
                            .max(0.0))
                    .round() as i32
                };
                self.control(&r.model.character,"position",json!({"x":coord(0,"w",(i as f64-(self.roles.len() as f64-1.0)/2.0)*48.0),"y":coord(1,"h",0.0)}))?;
            }
        }
        self.sync_compact(patch)
    }
}
