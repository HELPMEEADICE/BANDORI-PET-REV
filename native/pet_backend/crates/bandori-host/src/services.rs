//! Bounded request tables for trusted services. The shared IPC rings never
//! carry private chat requests, usernames, audio chunks or response bodies.
use crate::{
    api::now_ms,
    children::{Kind, Token},
    runtime::{Event, Runtime},
};
use anyhow::{ensure, Context, Result};
use pet_platform::tray::{self, Action, Spec};
use pet_services::{Event as Service, Services};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::mpsc::SyncSender,
    time::{Duration, Instant},
};
use tokio::sync::oneshot;

type Response = std::result::Result<Value, String>;
pub enum Reply {
    Service(oneshot::Sender<Response>),
    Plugin(SyncSender<Response>),
}
impl Reply {
    pub fn send(self, response: Response) {
        match self {
            Self::Service(tx) => {
                let _ = tx.send(response);
            }
            Self::Plugin(tx) => {
                let _ = tx.try_send(response);
            }
        }
    }
}
struct Pending {
    child: Token,
    deadline: Instant,
    reply: Reply,
}
struct Screen {
    context: Value,
    deadline: Instant,
    reply: oneshot::Sender<String>,
}
#[derive(Default)]
pub struct Bridge {
    next: u64,
    pending: HashMap<u64, Pending>,
    screens: HashMap<String, Screen>,
    pub tray: Option<tray::Tray>,
    pub tray_items: Vec<(String, Action, bool)>,
    pub radial_items: Vec<Value>,
    pub services: Option<Services>,
    pub screen_op: String,
    pub screen_revision: u64,
    pub round: (u64, u64, u64),
}
impl Bridge {
    pub fn retire(&mut self, id: Token, kind: &Kind) {
        let keys: Vec<_> = self
            .pending
            .iter()
            .filter(|(_, p)| p.child == id)
            .map(|(k, _)| *k)
            .collect();
        for key in keys {
            if let Some(p) = self.pending.remove(&key) {
                p.reply.send(Err("UNAVAILABLE".into()))
            }
        }
        if *kind == Kind::Compact {
            for (_, s) in self.screens.drain() {
                let _ = s.reply.send("presentation_failed".into());
            }
        }
    }
    pub fn close(&mut self) {
        for (_, p) in self.pending.drain() {
            p.reply.send(Err("UNAVAILABLE".into()))
        }
        for (_, s) in self.screens.drain() {
            let _ = s.reply.send("changed".into());
        }
        self.services.take();
        self.tray.take();
    }
}
impl Runtime {
    pub fn refresh_tray(&mut self) -> Result<()> {
        self.windows.labels = tray::labels(
            &self.install.root,
            self.config.value["language"].as_str().unwrap_or_default(),
        );
        if !self.install.tray {
            return Ok(());
        }
        let label = |k: &str, d: &str| self.windows.labels[k].as_str().unwrap_or(d).to_string();
        let mut items = vec![
            (label("MainTray.chat", "Chat"), Action::Chat, true),
            (
                label("MainTray.settings", "Settings"),
                Action::Settings,
                true,
            ),
        ];
        items.extend(self.bridge.tray_items.clone());
        items.push((label("MainTray.exit", "Exit"), Action::Exit, true));
        let spec = Spec {
            icon: self.install.root.join("logo.ico"),
            tooltip: if self.config.value["revue_theme"] == true {
                "Revue Starlight".into()
            } else {
                label("MainTray.tooltip", "BandoriPet")
            },
            items,
            hotkeys: self.config.value["global_hotkeys"].clone(),
        };
        if let Some(tray) = &self.bridge.tray {
            ensure!(tray.update(spec), "tray queue busy")
        } else {
            let tx = self.tx.clone();
            self.bridge.tray = Some(tray::Tray::start(spec, move |action| {
                if tx.try_send(Event::Tray(action)).is_err() {
                    tracing::warn!("tray event queue unavailable")
                }
            })?);
        }
        Ok(())
    }
    pub fn tray_action(&mut self, action: Action) -> Result<()> {
        if self.stopping {
            return Ok(());
        }
        match action {
            Action::Chat => self.chat(None, false)?,
            Action::Settings => self.open_settings(false, None)?,
            Action::Exit => self.stop(),
            Action::Toggle => self.apply(
                json!({"hide_live2d_model":self.config.value["hide_live2d_model"]!=true}),
                None,
                false,
                "",
            )?,
            Action::Resume => {
                if let Some(s) = &self.bridge.services {
                    s.screen_resumed()
                }
            }
            Action::Displays => self.displays_changed()?,
            Action::Plugin(plugin_id, component_id) => self.tray_plugin(plugin_id, component_id),
        }
        Ok(())
    }
    pub fn start_services(&mut self) -> Result<()> {
        let tx = self.tx.clone();
        let services = Services::start(
            self.install.data.clone(),
            self.install.root.clone(),
            self.config.value.clone(),
            move |evt| tx.try_send(Event::Service(evt)).is_ok(),
        )?;
        ensure!(
            services.set_lip_queue(self.install.paths[0].clone()),
            "invalid lip queue"
        );
        self.bridge.services = Some(services);
        self.facts();
        Ok(())
    }
    pub fn facts(&self) {
        if let Some(s) = &self.bridge.services {
            let busy = self
                .windows
                .compact
                .values()
                .any(|state| state["busy"] == true || state["draft"] == true);
            s.state(json!({"characters":self.models.characters().collect::<Vec<_>>(),"pets":self.pets(),"chat_busy":self.router.chat_busy().unwrap_or(true),"screen_busy":busy,
                "music_active":self.children.find(&Kind::Music).is_some(),"notification_available":self.bridge.tray.is_some()}));
        }
    }
    pub fn service(&mut self, event: Service) -> Result<()> {
        if self.stopping {
            return Ok(());
        }
        match event {
            Service::Broadcast(line) => {
                self.publish(&line)?;
                if let Some((kind, body)) = line.split_once('\t') {
                    if matches!(
                        kind,
                        "REMINDER_EVENT" | "CHAT_EVENT" | "AI_EVENT" | "POKE_USER"
                    ) {
                        self.overlay_event(kind, serde_json::from_str(body)?)?
                    }
                }
            }
            Service::Notify { title, text, reply } => {
                if let Some(tray) = &self.bridge.tray {
                    tray.notify(title, text, reply)
                } else {
                    let _ = reply.send(false);
                }
            }
            Service::Patch {
                expected,
                changes,
                reply,
            } => {
                if reply.is_closed() {
                    return Ok(());
                }
                let result = self.apply(changes, Some(&expected), false, "");
                let _ = reply.send(result.is_ok());
                result?;
            }
            Service::Chat {
                source,
                method,
                params,
                reply,
            } => self.chat_request(source, method, params, Reply::Service(reply)),
            Service::ScreenStatus(state) => {
                let round = (
                    state["epoch"].as_u64().unwrap_or(0),
                    state["request"].as_u64().unwrap_or(0),
                    state["revision"].as_u64().unwrap_or(0),
                );
                if round > self.bridge.round {
                    self.bridge.round = round;
                    self.bridge.screen_revision += 1;
                    self.status = format!(
                        "SCREEN_STATUS\t{}",
                        json!({"epoch":self.epoch,"request":self.sequence,"revision":self.bridge.screen_revision,"operation":self.bridge.screen_op,"code":state["code"],"next_at":state["next_at"]})
                    );
                    self.receipt(&self.status)?;
                }
            }
            Service::PresentScreen {
                context,
                text,
                reply,
            } => {
                let name = context["character"].as_str().unwrap_or_default().to_owned();
                if !self.roles.iter().any(|r| {
                    r.model.character == name
                        && r.instance == context["instance"]
                        && r.visible
                        && !r.pressed
                }) {
                    let _ = reply.send("changed".into());
                } else if self.bridge.screens.contains_key(&name)
                    || self
                        .windows
                        .compact
                        .get(&name)
                        .is_some_and(|v| v["busy"] == true || v["draft"] == true)
                {
                    let _ = reply.send("busy".into());
                } else if !reply.is_closed() {
                    let data = json!({"request":context["request"],"instance":context["instance"],"user_key":context["user_key"],"conv_id":context["conv_id"],"text":text,"expires_ms":context["expires_ms"].as_u64().unwrap_or_else(||now_ms()+3500)});
                    if self.bubble(&name, "present", data).is_ok() {
                        self.bridge.screens.insert(
                            name,
                            Screen {
                                context,
                                reply,
                                deadline: Instant::now() + Duration::from_millis(3500),
                            },
                        );
                    } else {
                        let _ = reply.send("presentation_failed".into());
                    }
                }
            }
        }
        Ok(())
    }
    pub fn screen_receipt(&mut self, name: &str, data: &Value) {
        if self
            .bridge
            .screens
            .get(name)
            .is_some_and(|s| s.context["request"] == data["request"])
        {
            if let Some(p) = self.bridge.screens.remove(name) {
                let result = if !self
                    .roles
                    .iter()
                    .any(|r| r.instance == p.context["instance"])
                {
                    "changed"
                } else {
                    data["code"]
                        .as_str()
                        .filter(|s| {
                            matches!(
                                *s,
                                "presented" | "history_failed" | "changed" | "busy" | "timeout"
                            )
                        })
                        .unwrap_or("presentation_failed")
                };
                if result == "presented" && !p.reply.is_closed() {
                    let history = json!({"character":name,"user_key":p.context["user_key"],"conv_id":data.get("conv_id").unwrap_or(&p.context["conv_id"])});
                    if let Err(e) = self.publish(&format!("SCREEN_HISTORY\t{history}")) {
                        tracing::warn!(%e,"screen history broadcast failed")
                    }
                }
                let _ = p.reply.send(result.into());
            }
        }
    }
    pub fn chat_request(&mut self, source: String, method: String, params: Value, reply: Reply) {
        if self.bridge.pending.len() >= 64 {
            return reply.send(Err("BUSY".into()));
        }
        let Some(id) = self.children.find(&Kind::Chat) else {
            return reply.send(Err("UNAVAILABLE".into()));
        };
        self.bridge.next += 1;
        let key = self.bridge.next;
        let msg = json!({"kind":"request","id":key,"source":source,"method":method,"params":params,"expires_ms":now_ms()+3500});
        if self.children.all[&id].send(msg.to_string()).is_err() {
            return reply.send(Err("BUSY".into()));
        }
        self.bridge.pending.insert(
            key,
            Pending {
                child: id,
                reply,
                deadline: Instant::now() + Duration::from_millis(3500),
            },
        );
    }
    pub fn gateway(&mut self, id: Token, msg: &Value) -> Result<()> {
        match msg["kind"].as_str() {
            Some("response") => {
                let key = msg["id"].as_u64().context("invalid response")?;
                if self.bridge.pending.get(&key).is_some_and(|p| p.child == id) {
                    if let Some(p) = self.bridge.pending.remove(&key) {
                        p.reply.send(if let Some(err) = msg["error"].as_str() {
                            Err(err.chars().take(100).collect())
                        } else {
                            Ok(msg["result"].clone())
                        });
                    }
                }
            }
            Some("audio") => {
                if let Some(s) = &self.bridge.services {
                    if !s.chat_audio(msg.clone()) {
                        tracing::warn!("companion audio unavailable")
                    }
                }
            }
            Some("before" | "notify" | "action" | "tool_call") => self.plugin_chat(id, msg)?,
            _ => {}
        }
        Ok(())
    }
    pub fn expire_requests(&mut self) {
        let now = Instant::now();
        let keys: Vec<_> = self
            .bridge
            .pending
            .iter()
            .filter(|(_, p)| now >= p.deadline)
            .map(|(k, _)| *k)
            .collect();
        for key in keys {
            if let Some(p) = self.bridge.pending.remove(&key) {
                p.reply.send(Err("TIMEOUT".into()))
            }
        }
        let names: Vec<_> = self
            .bridge
            .screens
            .iter()
            .filter(|(_, p)| {
                now >= p.deadline
                    || p.reply.is_closed()
                    || !self
                        .roles
                        .iter()
                        .any(|r| r.instance == p.context["instance"] && r.visible)
            })
            .map(|(k, _)| k.clone())
            .collect();
        for name in names {
            if let Some(s) = self.bridge.screens.remove(&name) {
                if self.windows.compact.contains_key(&name) {
                    let _ =
                        self.bubble(&name, "invalidate", json!({"request":s.context["request"]}));
                }
                let _ = s.reply.send("timeout".into());
            }
        }
    }
}
