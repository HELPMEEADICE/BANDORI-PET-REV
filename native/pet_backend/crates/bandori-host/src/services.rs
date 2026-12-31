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
// A displayed line is scoped to the compact process and the conversation
// that actually received it. Keep identities only, never the screen text.
struct Displayed {
    child: Token,
    request: u64,
    user: String,
    conversation: Option<i64>,
}

struct Screen {
    child: Token,
    permit: pet_services::Permit,
    context: Value,
    deadline: Instant,
    reply: oneshot::Sender<String>,
}
impl Screen {
    fn complete(
        self,
        name: &str,
        data: &Value,
        current: Option<&str>,
        publish: impl FnOnce(Value),
    ) -> Option<Displayed> {
        if self.reply.is_closed() {
            return None;
        }
        let result = if !self.permit.valid()
            || current.is_none()
            || current != self.context["instance"].as_str()
        {
            "changed"
        } else if Instant::now() >= self.deadline {
            "timeout"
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
        let conv = data.get("conv_id").unwrap_or(&self.context["conv_id"]);
        if result == "presented" && conv.is_i64() {
            publish(json!({"character":name,"user_key":self.context["user_key"],"conv_id":conv}));
        }
        self.reply.send(result.into()).ok()?;
        if !matches!(result, "presented" | "history_failed") {
            return None;
        }
        Some(Displayed {
            child: self.child,
            request: self.context["request"].as_u64()?,
            user: self.context["user_key"].as_str()?.to_owned(),
            conversation: conv.as_i64(),
        })
    }
}

#[derive(Default)]
pub struct Bridge {
    next: u64,
    pending: HashMap<u64, Pending>,
    screens: HashMap<String, Screen>,
    displayed: HashMap<String, Displayed>,
    pub tray: Option<tray::Tray>,
    pub tray_items: Vec<(String, Action, bool)>,
    pub radial_items: Vec<Value>,
    pub services: Option<Services>,
    pub screen_op: String,
    pub screen_revision: u64,
    pub round: (u64, u64, u64),
}
impl Bridge {
    fn accept_screen_report(&mut self, round: (u64, u64, u64), operation: &str) -> bool {
        if round <= self.round {
            return false;
        }
        let new_request = (round.0, round.1) > (self.round.0, self.round.1);
        self.round = round;
        if !operation.is_empty() {
            // A newer Apply or a failed save owns the banner, even when a
            // reply from the old worker reaches the queue afterwards.
            return operation == self.screen_op;
        }
        if new_request && round.1 != 0 {
            self.screen_op.clear();
        }
        self.screen_op.is_empty()
    }

    fn take_receipt(&mut self, name: &str, data: &Value) -> Option<Screen> {
        let screen = self.screens.get(name)?;
        if screen.context["request"] != data["request"]
            || data["request"].as_u64().is_none()
            || data
                .get("instance")
                .is_some_and(|v| *v != screen.context["instance"])
        {
            return None;
        }
        self.screens.remove(name)
    }
    pub fn has_screen(&self, name: &str) -> bool {
        self.screens.contains_key(name)
    }
    fn withdraw(
        &mut self,
        matches: impl Fn(&str, &str, Option<i64>) -> bool,
    ) -> Vec<(Token, String, u64)> {
        let mut withdrawn = Vec::new();
        for (name, item) in self
            .displayed
            .extract_if(|name, item| matches(name, &item.user, item.conversation))
        {
            withdrawn.push((item.child, name, item.request));
        }
        for (name, item) in self.screens.extract_if(|name, item| {
            matches(
                name,
                item.context["user_key"].as_str().unwrap_or_default(),
                item.context["conv_id"].as_i64(),
            )
        }) {
            if let Some(request) = item.context["request"].as_u64() {
                withdrawn.push((item.child, name, request));
            }
            let _ = item.reply.send("changed".into());
        }
        withdrawn
    }

    pub fn cancel_screen(&mut self, name: &str) {
        self.displayed.remove(name);
        if let Some(screen) = self.screens.remove(name) {
            let _ = screen.reply.send("changed".into());
        }
    }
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
            self.displayed.retain(|_, item| item.child != id);
            for (_, s) in self.screens.extract_if(|_, s| s.child == id) {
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
        self.displayed.clear();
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
        let (revue, icon) = tray_brand(&self.config.value, &self.install.root);
        let spec = Spec {
            icon,
            tooltip: if revue {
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
            // Filesystem paths are private to the outfit service. The public
            // pet snapshot never includes a local manifest or a captured file.
            let targets = self
                .roles
                .iter()
                .filter(|role| {
                    self.children
                        .all
                        .get(&role.id)
                        .is_some_and(|c| c.active() && c.ready)
                })
                .map(|role| {
                    json!({
                        "character":role.model.character,
                        "costume":role.model.costume,
                        "instance":role.instance,
                        "mode":role.mode,
                        "path":role.model.path,
                    })
                })
                .collect::<Vec<_>>();
            s.state(json!({
                "characters":self.models.characters().collect::<Vec<_>>(),
                "pets":self.pets(),
                "outfit_targets":targets,
                "chat_busy":self.router.chat_busy().unwrap_or(true),
                "screen_busy":busy,
                "music_active":self.children.find(&Kind::Music).is_some(),
                "notification_available":self.bridge.tray.is_some()
            }));
        }
    }
    pub fn service(&mut self, event: Service) -> Result<()> {
        if self.stopping {
            return Ok(());
        }
        match event {
            Service::Broadcast(line, permit) => {
                if !permit.valid() {
                    return Ok(());
                }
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
            Service::Notify {
                title,
                text,
                reply,
                permit,
            } => {
                if reply.is_closed() || permit.is_some_and(|p| !p.valid()) {
                    let _ = reply.send(false);
                    return Ok(());
                }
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
                permit,
            } => {
                if reply.is_closed() {
                    return Ok(());
                }
                if !permit.valid() {
                    let _ = reply.send(false);
                    return Ok(());
                }
                let result = self.apply_service(changes, &expected);
                let _ = reply.send(result.is_ok());
                result?;
            }
            Service::Chat {
                source,
                method,
                params,
                reply,
                permit,
            } => {
                if !reply.is_closed() && permit.valid() {
                    self.chat_request(source, method, params, Reply::Service(reply));
                }
            }
            Service::ScreenStatus(state) => {
                let round = (
                    state["epoch"].as_u64().unwrap_or(0),
                    state["request"].as_u64().unwrap_or(0),
                    state["revision"].as_u64().unwrap_or(0),
                );
                let op = state["operation"].as_str().unwrap_or_default();
                if self.bridge.accept_screen_report(round, op) {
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
                permit,
            } => {
                let name = context["character"].as_str().unwrap_or_default().to_owned();
                if !permit.valid()
                    || !self.roles.iter().any(|r| {
                        r.model.character == name
                            && r.instance == context["instance"]
                            && r.visible
                            && !r.pressed
                    })
                {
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
                                child: self
                                    .children
                                    .find(&Kind::Compact)
                                    .context("compact disconnected")?,
                                context,
                                permit,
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
        let Some(pending) = self.bridge.take_receipt(name, data) else {
            return;
        };
        let instance = self
            .roles
            .iter()
            .find(|r| r.model.character == name && r.visible && !r.pressed)
            .map(|r| r.instance.as_str());
        let child = pending.child;
        let displayed = pending.complete(name, data, instance, |history| {
            if let Err(e) = self.publish(&format!("SCREEN_HISTORY\t{history}")) {
                tracing::warn!(%e,"screen history broadcast failed")
            }
        });
        if let Some(identity) = displayed {
            self.bridge.displayed.insert(name.to_owned(), identity);
        } else if let Some(request) = data["request"].as_u64() {
            self.invalidate_screen(child, name, request);
        }
    }

    fn invalidate_screen(&self, child: Token, name: &str, request: u64) {
        // Never reopen a closed bubble or invalidate a new generation.
        let Some(c) = self
            .children
            .all
            .get(&child)
            .filter(|c| c.active() && c.kind == Kind::Compact)
        else {
            return;
        };
        let frame = json!({"kind":"compact","character":name,"command":"invalidate","data":{"request":request}});
        if let Err(error) = c.send(frame.to_string()) {
            tracing::warn!(%error, "screen invalidation not delivered");
        }
    }

    pub fn withdraw_screens(&mut self, matches: impl Fn(&str, &str, Option<i64>) -> bool) {
        for (id, name, request) in self.bridge.withdraw(matches) {
            self.invalidate_screen(id, &name, request);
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
                    || !p.permit.valid()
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
                if let Some(request) = s.context["request"].as_u64() {
                    self.invalidate_screen(s.child, &name, request);
                }
                let _ = s.reply.send("timeout".into());
            }
        }
    }
}

fn tray_brand(config: &Value, root: &std::path::Path) -> (bool, std::path::PathBuf) {
    let revue = config["revue_theme"].as_bool().unwrap_or_else(|| {
        let character = config["character"].as_str().unwrap_or_default();
        pet_assets::collection::pack(character).0 == pet_assets::collection::REVUE
    });
    if revue {
        let icon = root.join("band_logo/revue_starlight.png");
        if icon.is_file() {
            return (true, icon);
        }
    }
    (revue, root.join("logo.ico"))
}

#[test]
fn tray_follows_legacy_collection_until_given_an_explicit_preference() -> Result<()> {
    let folder = tempfile::tempdir()?;
    let root = folder.path();
    let fallback = root.join("logo.ico");
    let theme = root.join("band_logo/revue_starlight.png");
    let mut config = serde_json::json!({"character":"rs_204", "revue_theme":null});
    assert_eq!(tray_brand(&config, root), (true, fallback.clone()));
    std::fs::create_dir(root.join("band_logo"))?;
    std::fs::write(&theme, [])?;
    assert_eq!(tray_brand(&config, root), (true, theme.clone()));
    config["revue_theme"] = Value::Bool(false);
    assert_eq!(tray_brand(&config, root), (false, fallback.clone()));
    config["character"] = Value::from("rui");
    config["revue_theme"] = Value::Null;
    assert_eq!(tray_brand(&config, root), (false, fallback));
    config["revue_theme"] = Value::Bool(true);
    assert_eq!(tray_brand(&config, root), (true, theme));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn start(bridge: &mut Bridge, child: Token) -> oneshot::Receiver<String> {
        let (reply, rx) = oneshot::channel();
        bridge.screens.insert("a".into(), Screen {
            child, context:json!({"character":"a","instance":"pet","request":8,"user_key":"u","conv_id":13}),
            permit:pet_services::Authority::default().issue(),
            deadline:Instant::now()+Duration::from_secs(1),reply,
        });
        rx
    }

    #[test]
    fn revoked_presentation_never_announces_history_even_if_receiver_has_not_polled() {
        let mut bridge = Bridge::default();
        let mut rx = start(&mut bridge, 1);
        let route = pet_services::Authority::default();
        let mut screen = bridge.screens.remove("a").unwrap();
        screen.permit = route.issue();
        route.revoke();
        let receipt = json!({"request":8,"code":"presented","conv_id":13});
        let result = screen.complete("a", &receipt, Some("pet"), |_| panic!("stale history"));
        assert!(result.is_none());
        assert_eq!(rx.try_recv().unwrap(), "changed");
    }

    #[test]
    fn new_operation_rejects_late_status_and_idle_snapshots() {
        let mut bridge = Bridge {
            screen_op: "first".into(),
            ..Bridge::default()
        };
        assert!(!bridge.accept_screen_report((10, 0, 1), ""));
        assert!(bridge.accept_screen_report((10, 1, 2), "first"));
        bridge.screen_op = "failed".into();
        assert!(!bridge.accept_screen_report((10, 1, 3), "first"));
        assert!(!bridge.accept_screen_report((10, 1, 4), ""));
        assert_eq!(bridge.screen_op, "failed");
        assert!(bridge.accept_screen_report((10, 2, 5), ""));
        assert!(bridge.screen_op.is_empty());
        assert!(!bridge.accept_screen_report((10, 2, 4), ""));
        assert!(!bridge.accept_screen_report((10, 1, 7), "first"));
    }

    #[test]
    fn receipt_requires_matching_request_and_writes_before_broadcast() {
        for code in [
            "presented",
            "history_failed",
            "changed",
            "timeout",
            "unsupported",
        ] {
            let mut b = Bridge::default();
            let mut rx = start(&mut b, 1);
            assert!(b.take_receipt("a", &json!({"request":7})).is_none());
            assert!(b
                .take_receipt("a", &json!({"request":8,"instance":"stale"}))
                .is_none());
            let data = json!({"request":8,"code":code,"conv_id":42});
            let p = b.take_receipt("a", &data).unwrap();
            let mut history = vec![];
            let visible = p.complete("a", &data, Some("pet"), |v| {
                assert!(matches!(
                    rx.try_recv(),
                    Err(oneshot::error::TryRecvError::Empty)
                ));
                history.push(v);
            });
            assert_eq!(
                rx.try_recv().unwrap(),
                if code == "unsupported" {
                    "presentation_failed"
                } else {
                    code
                }
            );
            assert!(b.take_receipt("a", &data).is_none());
            assert_eq!(history.len(), usize::from(code == "presented"));
            assert_eq!(
                visible.is_some(),
                matches!(code, "presented" | "history_failed")
            );
            if let Some(item) = visible {
                assert_eq!(item.conversation, Some(42));
                b.displayed.insert("a".to_owned(), item);
                assert!(b.withdraw(|_, u, _| u != "u").is_empty());
                assert!(b.withdraw(|_, _, id| id == Some(13)).is_empty());
                assert_eq!(
                    b.withdraw(|name, u, id| name == "a" && u == "u" && id == Some(42)),
                    [(1, "a".to_owned(), 8)]
                );
                assert!(b.displayed.is_empty());
            }
            if code == "presented" {
                assert_eq!(
                    history[0],
                    json!({"character":"a","user_key":"u","conv_id":42})
                );
            }
        }
    }

    #[test]
    fn leaving_a_pending_conversation_cancels_before_late_receipt() {
        let mut b = Bridge::default();
        let mut rx = start(&mut b, 3);
        assert!(b.withdraw(|_, u, _| u == "other").is_empty());
        assert_eq!(
            b.withdraw(|name, u, conv| name == "a" && u == "u" && conv == Some(13)),
            [(3, "a".to_owned(), 8)]
        );
        assert_eq!(rx.try_recv().unwrap(), "changed");
        assert!(b.take_receipt("a", &json!({"request":8})).is_none());
        assert!(b.withdraw(|_, _, _| true).is_empty());
    }

    #[test]
    fn replaced_pet_cancelled_or_late_request_cannot_publish() {
        let mut b = Bridge::default();
        let data = json!({"request":8,"code":"presented","conv_id":13});
        let mut rx = start(&mut b, 2);
        b.retire(1, &Kind::Compact);
        let p = b.take_receipt("a", &data).unwrap();
        p.complete("a", &data, Some("other"), |_| panic!("obsolete pet"));
        assert_eq!(rx.try_recv().unwrap(), "changed");
        drop(start(&mut b, 3));
        b.take_receipt("a", &data)
            .unwrap()
            .complete("a", &data, Some("pet"), |_| panic!("cancelled"));
        let mut rx = start(&mut b, 4);
        let mut p = b.take_receipt("a", &data).unwrap();
        p.deadline = Instant::now();
        p.complete("a", &data, Some("pet"), |_| panic!("expired"));
        assert_eq!(rx.try_recv().unwrap(), "timeout");
    }
}
