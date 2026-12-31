use crate::{
    children::Kind,
    runtime::{Event, Runtime},
    services::Reply,
};
use anyhow::{bail, ensure, Context, Result};
use pet_platform::tray::Action;
use pet_plugin_host::{default_home, PluginHost, PluginOptions};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicU8, Ordering},
        mpsc::{self, SyncSender},
        Arc,
    },
    time::{Duration, Instant},
};
use tokio::sync::Semaphore;

/// The runtime actor owns the request and receipt transitions. A burst of
/// registrations produces at most one outstanding read and one follow-up.
pub(crate) struct WindowWork {
    refresh: AtomicU8,
    actions: Arc<Semaphore>,
}
impl Default for WindowWork {
    fn default() -> Self {
        Self {
            refresh: AtomicU8::new(0),
            actions: Arc::new(Semaphore::new(16)),
        }
    }
}
impl WindowWork {
    fn begin(&self) -> bool {
        let mut active = self.refresh.load(Ordering::Relaxed);
        loop {
            let next = if active == 0 { 1 } else { 2 };
            match self.refresh.compare_exchange_weak(
                active,
                next,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => return active == 0,
                Err(current) => active = current,
            }
        }
    }
    fn changed_while_reading(&self) -> bool {
        self.refresh.swap(0, Ordering::Relaxed) == 2
    }
}

pub struct Call {
    method: String,
    params: Value,
    deadline: Instant,
    reply: SyncSender<std::result::Result<Value, String>>,
}

impl Runtime {
    pub fn start_plugins(&mut self) -> Result<()> {
        let native = |name: &str| {
            self.install.executable(name).unwrap_or_else(|_| {
                self.install
                    .root
                    .join(format!("{name}{}", std::env::consts::EXE_SUFFIX))
            })
        };
        let (python_worker, python_args) = if self.install.dev {
            let interpreter = self.install.settings_command()?.get_program().to_owned();
            (
                interpreter.into(),
                vec![self
                    .install
                    .root
                    .join("plugin_worker.py")
                    .to_string_lossy()
                    .into_owned()],
            )
        } else {
            (
                self.install
                    .root
                    .join(format!("plugin_worker{}", std::env::consts::EXE_SUFFIX)),
                vec![],
            )
        };
        let options = PluginOptions {
            home: default_home()?,
            app_version: env!("CARGO_PKG_VERSION").to_owned(),
            safe_mode: self.install.safe,
            wasm_worker: native("bandori-wasm-worker"),
            lua_worker: native("bandori-lua-worker"),
            python_worker,
            python_args,
        };
        let events = self.tx.clone();
        self.plugins = Some(PluginHost::start(options, move |method, params| {
            let (reply, rx) = mpsc::sync_channel(1);
            let timeout = Duration::from_secs(4);
            events
                .try_send(Event::Plugin(Call {
                    method: method.into(),
                    params,
                    reply,
                    deadline: Instant::now() + timeout,
                }))
                .map_err(|_| "BUSY".to_string())?;
            rx.recv_timeout(timeout)
                .map_err(|_| "TIMEOUT".to_string())?
        })?);
        Ok(())
    }
    pub fn plugin_notify(&self, event: &str, payload: Value) {
        if let Some(host) = &self.plugins {
            if let Err(e) = host.client().notify(event, payload) {
                tracing::warn!(code = e.code(), event, "plugin delivery failed")
            }
        }
    }
    pub fn plugin_call(&mut self, call: Call) {
        let Call {
            method,
            params,
            deadline,
            reply,
        } = call;
        if self.stopping || Instant::now() >= deadline {
            let _ = reply.send(Err("UNAVAILABLE".into()));
            return;
        }
        if matches!(
            method.as_str(),
            "chat.info" | "chat.send" | "chat.message.local" | "chat.interrupt"
        ) {
            self.chat_request("plugin".into(), method, params, Reply::Plugin(reply));
            return;
        }
        if method == "native.tray.notify" {
            let Some(tray) = &self.bridge.tray else {
                let _ = reply.try_send(Err("UNAVAILABLE".into()));
                return;
            };
            let title = params["title"]
                .as_str()
                .unwrap_or("BandoriPet")
                .chars()
                .take(128)
                .collect();
            let text = params["text"]
                .as_str()
                .unwrap_or_default()
                .chars()
                .take(2048)
                .collect();
            let (result, receipt) = tokio::sync::oneshot::channel();
            tray.notify(title, text, result);
            tokio::spawn(async move {
                let outcome = match tokio::time::timeout_at(deadline.into(), receipt).await {
                    Ok(Ok(delivered)) => Ok(json!({"ok":delivered})),
                    Ok(Err(_)) => Err("UNAVAILABLE".into()),
                    Err(_) => Err("TIMEOUT".into()),
                };
                let _ = reply.try_send(outcome);
            });
            return;
        }
        let result = self
            .operation(&method, &params)
            .map_err(|_| "OPERATION_FAILED".into());
        let _ = reply.try_send(result);
    }
    fn operation(&mut self, method: &str, p: &Value) -> Result<Value> {
        pet_plugin_host::check_operation(method, p)?;
        let character = p["character"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or_else(|| self.roles.first().map(|r| r.model.character.as_str()))
            .unwrap_or_default()
            .to_owned();
        match method {
            "config.get" => {
                return Ok(self
                    .config
                    .value
                    .get(p["key"].as_str().context("missing key")?)
                    .unwrap_or(&p["default"])
                    .clone())
            }
            "config.set" => {
                let key = p["key"].as_str().context("missing key")?;
                self.apply(json!({(key):p["value"]}), None, false, "")?;
            }
            "native.config.patch" => {
                let changes = p
                    .get("changes")
                    .filter(|value| value.is_object())
                    .context("missing changes")?;
                self.apply(
                    changes.clone(),
                    p.get("expected").filter(|v| v.is_object()),
                    false,
                    "",
                )?;
            }
            "native.ipc" => {
                let mut peers = serde_json::Map::new();
                for (id, kind, character, shutdown) in self.router.peers()? {
                    peers.insert(
                        id,
                        json!({"kind":kind,"character":character,"shutdown_announced":shutdown}),
                    );
                }
                return Ok(json!({"peers":peers}));
            }
            "native.models" => {
                let mut result = self.models.list();
                if let Some(catalog) = result.as_object_mut() {
                    for (character, costumes) in catalog {
                        for costume in costumes.as_array_mut().into_iter().flatten() {
                            let Some(id) = costume.as_str() else {
                                continue;
                            };
                            if let Some(model) = self.models.resolve(character, id) {
                                *costume = json!({"id":model.costume,"path":model.path});
                            }
                        }
                    }
                }
                return Ok(result);
            }
            "windows.open_chat" => self.chat(p["character"].as_str(), p["show"] == false)?,
            "windows.open_settings" => self.open_settings(false, None)?,
            "pet.reload" => self.rescan_pets()?,
            "models.list" => {
                return Ok(serde_json::to_value(
                    self.models.selected(&self.config.value),
                )?)
            }
            "ipc.broadcast" => {
                let line = p["line"].as_str().context("missing line")?;
                ensure!(
                    line.len() < 65536 && !line.contains(['\r', '\n']),
                    "invalid frame"
                );
                self.publish(line)?;
                return Ok(json!(true));
            }
            "reminders.reload" => {
                let changes = self.config.reload()?;
                self.committed(changes, false, "")?;
                return Ok(json!(self.bridge.services.is_some()));
            }
            "app.quit" => self.stop(),
            "pet.info" => {
                return Ok(self
                    .pets()
                    .as_array()
                    .and_then(|a| a.iter().find(|v| v["character"] == character))
                    .cloned()
                    .unwrap_or(json!({})))
            }
            "pet.motion.play" => {
                let motion = p["motion"].as_str().unwrap_or_default();
                let expression = p["expression"].as_str().unwrap_or_default();
                ensure!(
                    ![character.as_str(), motion, expression]
                        .iter()
                        .any(|v| v.contains(['\r', '\n', '\t'])),
                    "invalid motion"
                );
                self.publish(&format!(
                    "PREVIEW_MOTION\t{character}\t{motion}\t{expression}"
                ))?;
            }
            "pet.position.set" | "pet.visibility.set" | "pet.expression.set" => self.control(
                &character,
                method.split('.').nth(1).context("missing command")?,
                p.clone(),
            )?,
            "radial.show_payload" => self.menu(
                p["character_id"]
                    .as_str()
                    .filter(|id| !id.is_empty())
                    .unwrap_or(&character),
                p.clone(),
            )?,
            "radial.close_menu" => self.dismiss_radial(
                p["character_id"]
                    .as_str()
                    .filter(|id| !id.is_empty())
                    .unwrap_or(&character),
            )?,
            "component.contributions.changed" => self.refresh_contributions(),
            "plugin.update_available" | "plugin.fault" => {
                if let Some(tray) = &self.bridge.tray {
                    let (reply, receipt) = tokio::sync::oneshot::channel();
                    tray.notify(
                        "BandoriPet".into(),
                        format!(
                            "{} • {}",
                            p["plugin_id"].as_str().unwrap_or_default(),
                            method
                        ),
                        reply,
                    );
                    tokio::spawn(async move {
                        if !matches!(receipt.await, Ok(true)) {
                            tracing::warn!("plugin notification unavailable")
                        }
                    });
                }
            }
            _ => bail!("unknown plugin operation"),
        }
        Ok(json!({"ok":true}))
    }

    fn refresh_contributions(&self) {
        let Some(host) = &self.plugins else { return };
        if self.stopping || !self.plugin_chat_state.windows.begin() {
            return;
        }
        let client = host.client();
        let tx = self.tx.clone();
        tokio::spawn(async move {
            let mut data = match client
                .request_async(
                    "component.windows.snapshot",
                    json!({}),
                    Duration::from_secs(2),
                )
                .await
            {
                Ok(value) => value,
                Err(error) => {
                    tracing::warn!(
                        code = error.code(),
                        "Plugin window registrations unavailable"
                    );
                    json!({"tray":[],"radial_menu":[]})
                }
            };
            let _ = tx
                .send(Event::Contributions(
                    data["tray"].take(),
                    data["radial_menu"].take(),
                ))
                .await;
        });
    }
    pub fn contributions(&mut self, tray: Value, radial: Value) -> Result<()> {
        if self.plugin_chat_state.windows.changed_while_reading() {
            self.refresh_contributions();
            return Ok(());
        }
        let item = |v: &Value| {
            let plugin = v["plugin_id"].as_str()?.to_owned();
            let id = v["id"].as_str()?.to_owned();
            let spec = &v["spec"];
            let label = spec["label"].as_str().unwrap_or(&id).to_owned();
            Some((label, plugin, id, spec["enabled"] != false))
        };
        self.bridge.tray_items = tray
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(item)
            .take(128)
            .map(|(label, plugin, id, enabled)| (label, Action::Plugin(plugin, id), enabled))
            .collect();
        self.bridge.radial_items=radial.as_array().into_iter().flatten().take(48).filter_map(|v|{
            let(label,plugin,id,enabled)=item(v)?;
            let spec=&v["spec"];
            let color=spec["color"].as_array().filter(|c|c.len()==3&&c.iter().all(|v|v.as_u64().is_some_and(|x|x<256))).map(|c|json!(c)).unwrap_or(json!([91,91,116]));
            Some(json!({"action":format!("plugin:{plugin}:{id}"),"label":label,"enabled":enabled,"glyph":spec["glyph"].as_str().unwrap_or_default(),"color":color}))
        }).collect();
        if let Some(id) = self.children.find(&Kind::Chat) {
            self.plugin_chat_refresh(id);
        }
        self.refresh_tray()
    }
    pub fn tray_plugin(&self, plugin: String, id: String) {
        let Some(host) = &self.plugins else { return };
        let Ok(permit) = self
            .plugin_chat_state
            .windows
            .actions
            .clone()
            .try_acquire_owned()
        else {
            tracing::warn!("Too many outstanding plugin window actions");
            return;
        };
        let client = host.client();
        tokio::spawn(async move {
            let _permit = permit;
            let data = json!({"plugin_id":plugin,"component_id":id});
            if let Ok(reply) = client
                .request_async(
                    "component.event.dispatch",
                    json!({"event":"tray.action.before","payload":data}),
                    Duration::from_secs(2),
                )
                .await
            {
                if reply["cancelled"] != true {
                    if let Err(error) =
                        client.notify("tray.action", reply.get("payload").cloned().unwrap_or(data))
                    {
                        tracing::warn!(
                            code = error.code(),
                            "Plugin tray action could not be delivered"
                        );
                    }
                }
            }
        });
    }
    pub fn radial_action(&mut self, character: &str, request: u64, action: &str) -> Result<()> {
        let Some(host) = &self.plugins else {
            return self.approved_action(character, request, action);
        };
        let permit = self
            .plugin_chat_state
            .windows
            .actions
            .clone()
            .try_acquire_owned()
            .context("Too many outstanding plugin window actions")?;
        let client = host.client();
        let tx = self.tx.clone();
        let (name, action) = (character.to_owned(), action.to_owned());
        tokio::spawn(async move {
            let _permit = permit;
            let data = json!({"character":name,"action":action});
            if let Ok(reply) = client
                .request_async(
                    "component.event.dispatch",
                    json!({"event":"radial.action.before","payload":data}),
                    Duration::from_secs(2),
                )
                .await
            {
                if reply["cancelled"] != true {
                    let approved = reply["payload"]["action"]
                        .as_str()
                        .unwrap_or(&action)
                        .to_owned();
                    let _ = tx.send(Event::RadialAction(name, request, approved)).await;
                }
            }
        });
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::WindowWork;

    #[test]
    fn coalesces_window_invalidations_while_a_read_is_in_flight() {
        let jobs = WindowWork::default();
        assert!(jobs.begin());
        for _ in 0..2048 {
            assert!(!jobs.begin());
        }
        assert!(jobs.changed_while_reading());
        assert!(jobs.begin());
        assert!(!jobs.changed_while_reading());
    }

    #[test]
    fn action_slots_return_to_the_pool_on_cancellation() {
        let jobs = WindowWork::default();
        let permits: Vec<_> = (0..16)
            .map(|_| jobs.actions.clone().try_acquire_owned().unwrap())
            .collect();
        assert!(jobs.actions.clone().try_acquire_owned().is_err());
        drop(permits);
        assert_eq!(jobs.actions.available_permits(), 16);
    }
}
