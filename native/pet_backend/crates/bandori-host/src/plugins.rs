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
    sync::mpsc::{self, SyncSender},
    time::{Duration, Instant},
};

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
        let result = self
            .operation(&method, &params)
            .map_err(|_| "OPERATION_FAILED".into());
        let _ = reply.try_send(result);
    }
    fn operation(&mut self, method: &str, p: &Value) -> Result<Value> {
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
            "windows.open_chat" => self.chat(None, false)?,
            "windows.open_settings" => self.open_settings(false, None)?,
            "pet.reload" => self.reload_pets()?,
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
            "radial.show_payload" => {
                self.menu(p["character_id"].as_str().unwrap_or(&character), p.clone())?
            }
            "radial.close_menu" => {
                self.dismiss_radial(p["character_id"].as_str().unwrap_or(&character))?
            }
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
        let client = host.client();
        let tx = self.tx.clone();
        tokio::task::spawn_blocking(move || {
            let load = |location: &str| {
                client.request(
                    "component.contributions.list",
                    json!({"kind":"ui","location":location}),
                    Duration::from_secs(1),
                )
            };
            if let (Ok(tray), Ok(radial)) = (load("tray"), load("radial_menu")) {
                let _ = tx.blocking_send(Event::Contributions(tray, radial));
            }
        });
    }
    pub fn contributions(&mut self, tray: Value, radial: Value) -> Result<()> {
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
        let client = host.client();
        tokio::task::spawn_blocking(move || {
            let data = json!({"plugin_id":plugin,"component_id":id});
            if let Ok(reply) = client.request(
                "component.event.dispatch",
                json!({"event":"tray.action.before","payload":data}),
                Duration::from_secs(2),
            ) {
                if reply["cancelled"] != true {
                    let _ =
                        client.notify("tray.action", reply.get("payload").cloned().unwrap_or(data));
                }
            }
        });
    }
    pub fn radial_action(&mut self, character: &str, request: u64, action: &str) -> Result<()> {
        let Some(host) = &self.plugins else {
            return self.approved_action(character, request, action);
        };
        let client = host.client();
        let tx = self.tx.clone();
        let (name, action) = (character.to_owned(), action.to_owned());
        tokio::task::spawn_blocking(move || {
            let data = json!({"character":name,"action":action});
            if let Ok(reply) = client.request(
                "component.event.dispatch",
                json!({"event":"radial.action.before","payload":data}),
                Duration::from_secs(2),
            ) {
                if reply["cancelled"] != true {
                    let approved = reply["payload"]["action"]
                        .as_str()
                        .unwrap_or(&action)
                        .to_owned();
                    let _ = tx.blocking_send(Event::RadialAction(name, request, approved));
                }
            }
        });
        Ok(())
    }
}
