//! Versioned control plane on inherited pipes only. No TCP listener and no
//! secrets or launch instructions in the public shared-memory broadcast.
use crate::{
    children::{Kind, Token, MAX_FRAME},
    runtime::{Event, Runtime},
};
use anyhow::{bail, ensure, Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Read, Write},
    time::{SystemTime, UNIX_EPOCH},
};
use tokio::sync::mpsc;

pub(crate) mod speech;

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn ensure_channel(channel: &str) -> Result<(), &'static str> {
    if matches!(
        channel,
        "portable" | "msi" | "inno" | "macos_app" | "linux_portable"
    ) {
        Ok(())
    } else {
        Err("invalid_request")
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    version: u32,
    id: u64,
    method: Method,
    #[serde(default)]
    params: Value,
    #[serde(default)]
    expires_ms: Option<u64>,
}
#[derive(Deserialize)]
enum Method {
    #[serde(rename = "runtime.cancel")]
    Cancel,
    #[serde(rename = "settings.values")]
    SettingsValues,
    #[serde(rename = "settings.command")]
    Submit,
    #[serde(rename = "companion.issue_pairing")]
    IssuePairing,
    #[serde(rename = "companion.revoke")]
    Revoke,
    #[serde(rename = "llm.test_connection")]
    Test,
    #[serde(rename = "llm.list_models")]
    List,
    #[serde(rename = "memory.context")]
    Memory,
    #[serde(rename = "database.usage")]
    Usage,
    #[serde(rename = "audio.list_devices")]
    Audio,
    #[serde(rename = "audio.test_speech")]
    Speech,
    #[serde(rename = "scheduler.reload")]
    Scheduler,
    #[serde(rename = "screen.status")]
    Screen,
    #[serde(rename = "plugin.status")]
    Plugins,
    #[serde(rename = "update.check")]
    CheckUpdate,
    #[serde(rename = "update.version")]
    Version,
    #[serde(rename = "character.list")]
    Characters,
    #[serde(rename = "runtime.status")]
    Status,
    #[serde(rename = "runtime.shutdown")]
    Shutdown,
    #[serde(rename = "runtime.restart")]
    Restart,
    #[serde(rename = "runtime.subscribe")]
    Subscribe,
    #[serde(rename = "config.get")]
    Get,
    #[serde(rename = "config.patch")]
    Patch,
    #[serde(rename = "models.list")]
    Models,
    #[serde(rename = "models.switch")]
    Switch,
    #[serde(rename = "pet.reload")]
    Reload,
    #[serde(rename = "pet.control")]
    Control,
    #[serde(rename = "chat.open")]
    Chat,
    #[serde(rename = "radial.open")]
    Radial,
    #[serde(rename = "settings.open")]
    Settings,
    #[serde(rename = "settings.close")]
    Close,
    #[serde(rename = "diagnostics.ipc")]
    Stats,
    #[serde(rename = "platform.displays")]
    Displays,
}

impl Method {
    // A pairing reply contains a one-use URI. Check the channel before
    // allocating a task or consulting the service, even when it is offline.
    fn permits(&self, settings: bool) -> bool {
        match self {
            Self::IssuePairing | Self::Revoke | Self::Submit | Self::SettingsValues => settings,
            Self::Control | Self::Shutdown => !settings,
            _ => true,
        }
    }
}

#[derive(Default)]
pub struct Jobs {
    sequence: u64,
    settings_topics: Option<(Token, Vec<String>)>,
    output: Option<Output>,
    running: std::collections::HashMap<(Option<Token>, u64), (u64, tokio::task::JoinHandle<()>)>,
}
impl Jobs {
    pub fn close(&mut self) {
        for (_, (_, task)) in self.running.drain() {
            task.abort()
        }
    }
    pub fn disconnect(&mut self, id: Token) {
        if self
            .settings_topics
            .as_ref()
            .is_some_and(|(peer, _)| *peer == id)
        {
            self.settings_topics = None;
        }
        self.running.retain(|(owner, _), (_, task)| {
            if *owner == Some(id) {
                task.abort();
                false
            } else {
                true
            }
        });
    }
}
fn audio_devices(root: &std::path::Path) -> std::result::Result<Value, &'static str> {
    let audio = pet_speech::portaudio(root).map_err(|_| "audio_unavailable")?;
    let devices = audio.microphones().map_err(|_| "audio_unavailable")?;
    Ok(Value::Array(
        devices
            .into_iter()
            .map(|d| json!({"id":d.id,"name":d.name}))
            .collect(),
    ))
}
// The optional diagnostic controller can stop reading at any time. Never
// block the owner or its shutdown path on a full OS pipe.
struct Output {
    frames: Option<std::sync::mpsc::SyncSender<String>>,
    drained: std::sync::mpsc::Receiver<()>,
}
impl Output {
    fn send(&self, frame: Value) -> bool {
        let line = frame.to_string();
        line.len() <= MAX_FRAME
            && self
                .frames
                .as_ref()
                .is_some_and(|tx| tx.try_send(line).is_ok())
    }
}
impl Drop for Output {
    fn drop(&mut self) {
        self.frames.take();
        if self
            .drained
            .recv_timeout(std::time::Duration::from_millis(500))
            .is_err()
        {
            tracing::warn!("control pipe did not drain");
        }
    }
}
impl Jobs {
    pub fn listen(&mut self, tx: mpsc::Sender<Event>) -> Result<()> {
        let (output, rx) = std::sync::mpsc::sync_channel::<String>(64);
        let (done, drained) = std::sync::mpsc::sync_channel(1);
        let events = tx.clone();
        std::thread::Builder::new()
            .name("control replies".into())
            .spawn(move || {
                let mut out = io::stdout().lock();
                for line in rx {
                    if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
                        let _ = events.blocking_send(Event::Stop);
                        break;
                    }
                }
                let _ = done.send(());
            })?;
        self.output = Some(Output {
            frames: Some(output),
            drained,
        });

        std::thread::Builder::new()
            .name("control pipe".into())
            .spawn(move || {
                let mut input = io::stdin().lock();
                loop {
                    let mut line = String::new();
                    match (&mut input).take(MAX_FRAME as u64 + 1).read_line(&mut line) {
                        Ok(0) | Err(_) => break,
                        Ok(n) if n > MAX_FRAME => break,
                        _ => {
                            if tx.blocking_send(Event::Request(line)).is_err() {
                                return;
                            }
                        }
                    }
                }
                let _ = tx.blocking_send(Event::Stop);
            })?;
        Ok(())
    }
}

impl Runtime {
    pub fn emit(&self, name: &str, data: Value) {
        let external = self.subscriptions.iter().any(|s| s == name);
        let settings = self
            .jobs
            .settings_topics
            .as_ref()
            .filter(|(_, topics)| topics.iter().any(|s| s == name));
        if !external && settings.is_none() {
            return;
        }
        let frame = json!({"version":1,"event":name,"data":data});
        if let Some((id, _)) = settings {
            if let Some(child) = self.children.all.get(id) {
                if let Err(e) = child.send(format!("RUNTIME\t{frame}")) {
                    tracing::warn!(%e,"settings subscriber unavailable")
                }
            }
        }
        if external
            && !self
                .jobs
                .output
                .as_ref()
                .is_some_and(|output| output.send(frame))
        {
            tracing::warn!("observer disconnected or over capacity");
            let _ = self.tx.try_send(Event::Stop);
        }
    }
    pub fn request(&mut self, line: &str, owner: Option<Token>) {
        let mut stop_after_reply = false;
        let response = match serde_json::from_str::<Request>(line) {
            Ok(req) => {
                let id = req.id;
                let result = if !crate::config::exact_integers(line.as_bytes()) {
                    Err("invalid_request")
                } else if req.version != 1 {
                    Err("version")
                } else if req.expires_ms.is_some_and(|e| e <= now_ms()) {
                    Err("timeout")
                } else if self.jobs.running.contains_key(&(owner, id)) {
                    Err("busy")
                } else if !req.method.permits(owner.is_some()) {
                    Err("forbidden")
                } else if matches!(
                    req.method,
                    Method::Test
                        | Method::IssuePairing
                        | Method::Revoke
                        | Method::CheckUpdate
                        | Method::List
                        | Method::Memory
                        | Method::Usage
                        | Method::Audio
                        | Method::Speech
                        | Method::Plugins
                ) {
                    if self.jobs.running.len() >= 16 {
                        Err("busy")
                    } else {
                        self.job(owner, req);
                        return;
                    }
                } else if matches!(req.method, Method::Cancel) {
                    if let Some((_, job)) = req.params["id"]
                        .as_u64()
                        .and_then(|id| self.jobs.running.remove(&(owner, id)))
                    {
                        job.abort();
                        Ok(json!(true))
                    } else {
                        Ok(json!(false))
                    }
                } else if matches!(req.method, Method::Shutdown | Method::Restart)
                    || (matches!(req.method, Method::Submit) && req.params["command"] == "EXIT")
                {
                    self.restart = matches!(req.method, Method::Restart);
                    stop_after_reply = true;
                    Ok(json!(true))
                } else {
                    self.execute(owner, req).map_err(|e| {
                        let message = e.to_string();
                        tracing::warn!(%e,"request failed");
                        if message.contains("conflict") {
                            "conflict"
                        } else if message.contains("busy") {
                            "busy"
                        } else {
                            "invalid_request"
                        }
                    })
                };
                match result {
                    Ok(value) => json!({"version":1,"id":id,"result":value}),
                    Err(code) => json!({"version":1,"id":id,"error":{"code":code}}),
                }
            }
            Err(_) => {
                let id = serde_json::from_str::<Value>(line)
                    .ok()
                    .and_then(|m| m["id"].as_u64());
                json!({"version":1,"id":id,"error":{"code":"malformed"}})
            }
        };
        self.respond(owner, response);
        if stop_after_reply {
            self.stop_after_reply(owner.is_some());
        }
    }
    pub fn complete_request(&mut self, owner: Option<Token>, id: u64, stamp: u64, response: Value) {
        if self
            .jobs
            .running
            .get(&(owner, id))
            .is_some_and(|(n, _)| *n == stamp)
        {
            // A preview emits one start event before the terminal reply.
            // Keep the same cancellation owner and generation for both.
            if response.get("event").is_none() {
                self.jobs.running.remove(&(owner, id));
            }
            self.respond(owner, response)
        }
    }
    fn respond(&mut self, owner: Option<Token>, response: Value) {
        if let Some(id) = owner {
            if let Some(child) = self.children.all.get(&id) {
                if let Err(e) = child.send(format!("RUNTIME\t{response}")) {
                    tracing::warn!(%e,"reply unavailable")
                }
            }
        } else if !self
            .jobs
            .output
            .as_ref()
            .is_some_and(|output| output.send(response))
        {
            self.stop()
        }
    }
    fn job(&mut self, owner: Option<Token>, req: Request) {
        let tx = self.tx.clone();
        let id = req.id;
        self.jobs.sequence += 1;
        let stamp = self.jobs.sequence;
        let timeout = std::time::Duration::from_millis(
            req.expires_ms
                .unwrap_or_else(|| now_ms() + 30000)
                .saturating_sub(now_ms())
                .min(120000),
        );
        let cfg = matches!(req.method, Method::Memory).then(|| self.config.value.clone());
        let db_path = self.install.data.join("data.db");
        let root = self.install.root.clone();
        let plugins = self.plugins.as_ref().map(|h| h.client());
        let companion = self
            .bridge
            .services
            .as_ref()
            .filter(|_| matches!(req.method, Method::IssuePairing | Method::Revoke))
            .map(pet_services::Services::companion_settings);
        let task = tokio::spawn(async move {
            let progress = tx.clone();
            let work = async move {
                let p = req.params;
                match req.method {
                    Method::IssuePairing => companion.ok_or("unavailable")?.issue_pairing(p).await,
                    Method::Revoke => companion.ok_or("unavailable")?.revoke(p).await,
                    Method::CheckUpdate => {
                        let channel = p["channel"].as_str().ok_or("invalid_request")?;
                        ensure_channel(channel)?;
                        pet_update::check(channel, env!("CARGO_PKG_VERSION"))
                            .await
                            .map_err(|_| "update_unavailable")
                    }
                    Method::Test => pet_agent::test_connection(&p)
                        .await
                        .map(|()| json!(true))
                        .map_err(|_| "connection_failed"),
                    Method::List => pet_agent::list_models(&p)
                        .await
                        .map(|v| json!(v))
                        .map_err(|_| "connection_failed"),
                    Method::Plugins => plugins
                        .ok_or("unavailable")?
                        .request_async("component.plugins.status", json!({}), timeout)
                        .await
                        .map_err(|_| "unavailable"),
                    Method::Audio => tokio::task::spawn_blocking(move || audio_devices(&root))
                        .await
                        .map_err(|_| "unavailable")?,
                    Method::Speech => {
                        speech::preview(root, p, || async {
                            progress
                                .send(Event::Response(owner, id, stamp, speech::started(id)))
                                .await
                                .map_err(|_| "unavailable")
                        })
                        .await
                    }
                    Method::Usage | Method::Memory => tokio::task::spawn_blocking(move || {
                        let db = pet_db::Database::open(&db_path).map_err(|_| "database")?;
                        if let Some(cfg) = cfg {
                            let name = p["character"].as_str().ok_or("invalid_request")?;
                            pet_agent::memory_context(&db, &cfg, name)
                                .map(|v| json!(v))
                                .map_err(|_| "database")
                        } else {
                            let op = match p["period"].as_str() {
                                Some("week") => "get_usage_week",
                                Some("all") => "get_usage_all_time",
                                _ => "get_usage_today",
                            };
                            db.call(op, &json!({})).map_err(|_| "database")
                        }
                    })
                    .await
                    .map_err(|_| "database")?,
                    _ => Err("invalid_request"),
                }
            };
            let result = tokio::time::timeout(timeout, work)
                .await
                .unwrap_or(Err("timeout"));
            let response = match result {
                Ok(value) => json!({"version":1,"id":id,"result":value}),
                Err(code) => json!({"version":1,"id":id,"error":{"code":code}}),
            };
            let _ = tx.send(Event::Response(owner, id, stamp, response)).await;
        });
        self.jobs.running.insert((owner, id), (stamp, task));
    }
    fn execute(&mut self, owner: Option<Token>, req: Request) -> Result<Value> {
        let p = &req.params;
        let character = p["character"].as_str();
        match req.method {
            Method::SettingsValues => return self.settings_values(&p["keys"]),
            Method::Submit => {
                let cmd = p["command"].as_str().context("missing command")?;
                ensure!(
                    matches!(
                        cmd,
                        "SETTINGS" | "LAUNCH" | "EXIT" | "MODEL" | "SCREEN_SETTINGS_QUERY"
                    ),
                    "invalid command"
                );
                self.settings_line(
                    &self.settings_peer.clone(),
                    cmd,
                    p["body"].as_str().unwrap_or_default(),
                )?;
            }
            Method::Scheduler => {
                if let Some(s) = &self.bridge.services {
                    s.reload(self.config.value.clone());
                } else {
                    bail!("scheduler unavailable")
                }
            }
            Method::Screen => {
                return Ok(self
                    .status
                    .split_once('\t')
                    .and_then(|(_, v)| serde_json::from_str(v).ok())
                    .unwrap_or(Value::Null))
            }
            Method::Version => {
                return Ok(
                    json!({"version":env!("CARGO_PKG_VERSION"),"platform":std::env::consts::OS,"arch":std::env::consts::ARCH}),
                )
            }
            Method::Characters => {
                return Ok(json!(self
                    .models
                    .list()
                    .as_object()
                    .context("invalid catalog")?
                    .keys()
                    .collect::<Vec<_>>()))
            }
            Method::Test
            | Method::IssuePairing
            | Method::Revoke
            | Method::CheckUpdate
            | Method::List
            | Method::Usage
            | Method::Memory
            | Method::Plugins
            | Method::Audio
            | Method::Speech
            | Method::Cancel => bail!("invalid dispatch"),
            Method::Status => {
                return Ok(
                    json!({"pid":std::process::id(),"revision":self.config.revision,"children":self.children.status(),"pets":self.pets(),"wizard":self.wizard,"radial":self.windows.opened(),"compact":self.windows.compact}),
                )
            }
            Method::Shutdown | Method::Restart => bail!("invalid direct lifecycle dispatch"),
            Method::Subscribe => {
                let topics: Vec<String> = serde_json::from_value(p["topics"].clone())?;
                ensure!(
                    topics.len() <= 16
                        && topics.iter().all(|s| matches!(
                            s.as_str(),
                            "configuration.changed"
                                | "process.exited"
                                | "pet.event"
                                | "window.ready"
                        )),
                    "invalid topic"
                );
                if let Some(id) = owner {
                    self.jobs.settings_topics = Some((id, topics));
                } else {
                    self.subscriptions = topics;
                }
            }
            Method::Get => {
                let key = p["key"].as_str().context("key required")?;
                return Ok(
                    json!({"value":self.config.public_value(key)?,"revision":self.config.revision}),
                );
            }
            Method::Patch => {
                if let Some(rev) = p.get("revision") {
                    ensure!(
                        *rev == self.config.revision && !self.config.changed(),
                        "configuration conflict"
                    )
                }
                if owner.is_some() {
                    return self.commit_page(p["changes"].clone(), p.get("expected"));
                }
                self.apply(p["changes"].clone(), p.get("expected"), false, "")?;
                return Ok(json!({"revision":self.config.revision}));
            }
            Method::Models => return Ok(self.models.list()),
            Method::Switch => {
                let next = self.models.switch(
                    &self.config.value,
                    character.context("character required")?,
                    p["costume"].as_str().unwrap_or_default(),
                )?;
                self.apply(next, None, false, "")?;
                if self.roles.is_empty() {
                    self.reload_pets()?;
                }
            }
            Method::Reload => self.rescan_pets()?,
            Method::Control => {
                let cmd = p["command"].as_str().context("command required")?;
                ensure!(
                    matches!(
                        cmd,
                        "position" | "status" | "motion" | "expression" | "visibility"
                    ),
                    "unsupported control"
                );
                self.control(
                    character.context("character required")?,
                    cmd,
                    p.get("data").cloned().unwrap_or(json!({})),
                )?;
            }
            Method::Chat => self.chat(character, false)?,
            Method::Radial => self.menu(character.context("character required")?, p.clone())?,
            Method::Settings => self.open_settings(false, character)?,
            Method::Close => {
                if self.children.find(&Kind::Settings).is_some() {
                    self.publish("CLOSE_SETTINGS")?
                } else {
                    bail!("settings not running")
                }
            }
            Method::Stats => return Ok(serde_json::to_value(self.router.stats()?)?),
            Method::Displays => return Ok(pet_platform::desktop()),
        }
        Ok(json!(true))
    }
}
