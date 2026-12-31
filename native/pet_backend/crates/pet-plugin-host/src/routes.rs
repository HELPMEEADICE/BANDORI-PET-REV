//! Handles are local to an authenticated connection. Routing snapshots never
//! hold a registry borrow across a callback, including nested call_next.
use crate::{
    error::{denied, object, required},
    policy,
    supervisor::Supervisor,
    transport::Peer,
    Error, Result,
};
use pet_plugin_core::{
    is_sensitive_key, merge_patch, permission_allowed, redact_secrets, require_event,
    require_permission, restore_secrets, ContributionRegistry, EventRouter, ServiceRegistry,
};
use serde_json::{json, Value};
use std::{collections::HashMap, rc::Rc, time::Duration};

const SERVICES: &[(&str, &str)] = &[
    ("app.info", ""),
    ("config.get", "config.read"),
    ("config.set", "config.write"),
    ("windows.open_chat", "chat.window"),
    ("windows.open_settings", "ui.settings"),
    ("pet.reload", "pet.control"),
    ("models.list", "models.read"),
    ("ipc.broadcast", "ipc.raw"),
    ("reminders.reload", "reminders.write"),
    ("app.quit", "app.quit"),
    ("pet.info", "pet.read"),
    ("pet.motion.play", "pet.control"),
    ("pet.expression.set", "pet.control"),
    ("pet.position.set", "pet.control"),
    ("pet.visibility.set", "pet.control"),
    ("chat.info", "chat.read"),
    ("chat.send", "chat.send"),
    ("chat.message.local", "chat.write"),
    ("chat.interrupt", "chat.control"),
];
const HANDLER: Duration = Duration::from_secs(10);
const HOOK: Duration = Duration::from_millis(500);
const MAX_REGISTRATIONS: usize = 4096;
const MAX_SPEC: usize = 256 << 10;

#[derive(Clone)]
struct Callback {
    peer: u64,
    plugin: String,
    id: String,
    service: Option<String>,
    owner: String,
}

fn priority(data: &Value) -> i64 {
    data["priority"]
        .as_i64()
        .unwrap_or_default()
        .clamp(-1000, 1000)
}

type Contribution = (String, String, String);

pub struct Routes {
    events: EventRouter,
    services: ServiceRegistry,
    contributions: ContributionRegistry,
    owners: HashMap<Contribution, (u64, usize)>,
    callbacks: HashMap<u64, Callback>,
    seq: u64,
    pub started: Option<Value>,
    shutdown_announced: bool,
    pub chat_generation: u64,
}

impl Default for Routes {
    fn default() -> Self {
        let mut services = ServiceRegistry::default();
        for (name, permission) in SERVICES {
            services.register(name, permission, "core", 0, 0);
        }
        Self {
            events: EventRouter::default(),
            services,
            contributions: ContributionRegistry::default(),
            owners: HashMap::new(),
            callbacks: HashMap::new(),
            seq: 0,
            started: None,
            shutdown_announced: false,
            chat_generation: 0,
        }
    }
}

impl Routes {
    pub fn has(&self, event: &str) -> bool {
        !self.events.subscriptions(event).is_empty()
    }
    fn subscriptions(&self, event: &str) -> Vec<Callback> {
        self.events
            .subscriptions(event)
            .into_iter()
            .filter_map(|id| self.callbacks.get(&id).cloned())
            .collect()
    }
    fn next(&mut self) -> Result<u64> {
        if self.callbacks.len() >= MAX_REGISTRATIONS {
            return Err(Error::Busy);
        }
        self.seq = self.seq.checked_add(1).ok_or(Error::Busy)?;
        Ok(self.seq)
    }
    fn bind(&mut self, handle: u64, old: Option<u64>, callback: Callback) {
        if let Some(previous) = old {
            self.callbacks.remove(&previous);
        }
        self.callbacks.insert(handle, callback);
    }
    fn unregister(&mut self, old: Option<u64>) {
        if let Some(handle) = old {
            self.callbacks.remove(&handle);
        }
    }
    fn remove_callback(&mut self, cb: &Callback) {
        let old = match &cb.service {
            Some(service) => self.services.unregister(service, &cb.owner),
            None => self.events.unsubscribe(&cb.plugin, &cb.id),
        };
        self.unregister(old);
    }
    /// Return true only when the disconnected peer could affect published
    /// snapshots. Closing an idle settings panel must not revoke chat tools.
    pub fn remove_peer(&mut self, key: u64) -> bool {
        let old_count = self.owners.len();
        let callbacks = self
            .callbacks
            .values()
            .filter(|cb| cb.peer == key)
            .cloned()
            .collect::<Vec<_>>();
        let lost_events = callbacks.iter().any(|cb| cb.service.is_none());
        for cb in callbacks {
            self.remove_callback(&cb);
        }
        self.owners.retain(|(kind, plugin, id), (peer, _)| {
            if *peer == key {
                self.contributions.unregister(kind, plugin, id);
            }
            *peer != key
        });
        lost_events || old_count != self.owners.len()
    }
    pub fn register_component(&mut self, peer: &Peer, params: &Value) -> Result<Value> {
        let items = params["services"]
            .as_array()
            .ok_or_else(|| Error::invalid("services must be an array"))?;
        if items.len() > 256 || self.callbacks.len() + items.len() > MAX_REGISTRATIONS {
            return Err(Error::Busy);
        }
        for item in items {
            required(item, "name")?;
        }
        let owner = format!("component:{}:{}", peer.identity, peer.key);
        for handle in self.services.unregister_owner(&owner) {
            self.callbacks.remove(&handle);
        }
        for item in items {
            let name = required(item, "name")?;
            let handle = self.next()?;
            let old = self.services.register(
                name,
                item["permission"].as_str().unwrap_or_default(),
                &owner,
                priority(item),
                handle,
            );
            self.bind(
                handle,
                old,
                Callback {
                    peer: peer.key,
                    plugin: String::new(),
                    id: String::new(),
                    owner: owner.clone(),
                    service: Some(name.into()),
                },
            );
        }
        Ok(json!({"ok":true}))
    }

    pub fn registration(
        &mut self,
        peer: &Peer,
        id: &str,
        method: &str,
        data: &Value,
        native: bool,
        grants: &Value,
    ) -> Result<bool> {
        let owner = format!("plugin:{id}");
        let require = |name: &str| require_permission(id, native, grants, name);
        match method {
            "events.subscribe" => {
                let event = required(data, "event")?;
                require_event(
                    id,
                    native,
                    grants,
                    if event.ends_with(".before") {
                        "intercept"
                    } else {
                        "observe"
                    },
                    event,
                )?;
                let callback = required(data, "subscription_id")?;
                let handle = self.next()?;
                let old = self
                    .events
                    .subscribe(id, callback, event, priority(data), handle);
                self.bind(
                    handle,
                    old,
                    Callback {
                        peer: peer.key,
                        plugin: id.into(),
                        id: callback.into(),
                        service: None,
                        owner,
                    },
                );
                return Ok(event == "chat.message.before");
            }
            "events.unsubscribe" => {
                let old = self
                    .events
                    .unsubscribe(id, required(data, "subscription_id")?);
                self.unregister(old);
                return Ok(true);
            }
            "services.register" => {
                require("services.register")?;
                let name = required(data, "name")?;
                let callback = required(data, "registration_id")?;
                let handle = self.next()?;
                let old = self.services.register(
                    name,
                    data["permission"].as_str().unwrap_or_default(),
                    &owner,
                    priority(data),
                    handle,
                );
                self.bind(
                    handle,
                    old,
                    Callback {
                        peer: peer.key,
                        plugin: id.into(),
                        id: callback.into(),
                        service: Some(name.into()),
                        owner,
                    },
                );
            }
            "services.unregister" => {
                let old = self.services.unregister(required(data, "name")?, &owner);
                self.unregister(old);
            }
            "commands.register" | "tools.register" => {
                let kind = if method == "commands.register" {
                    require("commands.register")?;
                    "commands"
                } else {
                    require("llm.tools")?;
                    "tools"
                };
                self.contribute(
                    peer.key,
                    kind,
                    id,
                    required(data, "registration_id")?,
                    object(data, "spec")?.clone(),
                )?;
                return Ok(true);
            }
            "commands.unregister" | "tools.unregister" | "ui.remove" => {
                let kind = method.split('.').next().unwrap_or_default();
                let item = required(
                    data,
                    if kind == "ui" {
                        "component_id"
                    } else {
                        "registration_id"
                    },
                )?;
                self.contributions.unregister(kind, id, item);
                self.owners.remove(&(kind.into(), id.into(), item.into()));
                return Ok(true);
            }
            "ui.register" | "ui.update" => {
                let spec = if method == "ui.register" {
                    object(data, "spec")?.clone()
                } else {
                    let item = required(data, "component_id")?;
                    let mut current = self
                        .contributions
                        .get("ui", item, Some(id))
                        .ok_or_else(|| Error::remote("not_found", "Unknown UI component"))?;
                    let updated =
                        merge_patch(current["spec"].take(), object(data, "patch")?.clone());
                    if updated["id"] != item {
                        return Err(Error::invalid("UI component identity cannot change"));
                    }
                    updated
                };
                let location = required(&spec, "location")?;
                if spec.get("schema_version").is_some_and(|v| v != 1)
                    || !matches!(
                        location,
                        "settings_page" | "tray" | "radial_menu" | "chat_action" | "pet_overlay"
                    )
                {
                    return Err(Error::invalid("Unsupported UI location or schema"));
                }
                require(&format!("ui.{location}"))?;
                let item = required(&spec, "id")?.to_owned();
                self.contribute(peer.key, "ui", id, &item, spec)?;
                return Ok(true);
            }
            _ => return Err(crate::error::method_unknown()),
        }
        Ok(false)
    }
    fn contribute(
        &mut self,
        peer: u64,
        kind: &str,
        plugin: &str,
        item: &str,
        spec: Value,
    ) -> Result<()> {
        let key = (kind.into(), plugin.into(), item.into());
        let bytes = serde_json::to_vec(&spec)
            .map_err(|_| Error::invalid("Invalid contribution"))?
            .len();
        let current = self.owners.values().map(|(_, n)| n).sum::<usize>()
            - self.owners.get(&key).map(|(_, n)| *n).unwrap_or_default();
        if bytes > MAX_SPEC || current + bytes > 16 << 20 || self.owners.len() >= MAX_REGISTRATIONS
        {
            return Err(Error::remote(
                "contribution_limit",
                "Too many or oversized plugin contributions",
            ));
        }
        self.owners.insert(key, (peer, bytes));
        self.contributions.register(kind, plugin, item, spec);
        Ok(())
    }
    pub fn list(&self, data: &Value) -> Value {
        Value::Array(self.contributions.list(
            data["kind"].as_str().unwrap_or("ui"),
            data["location"].as_str().unwrap_or_default(),
        ))
    }
    fn contribution(&self, data: &Value) -> Result<Callback> {
        let kind = required(data, "kind")?;
        let id = required(data, "id")?;
        let missing = || Error::remote("not_found", "Unknown plugin contribution");
        if !matches!(kind, "commands" | "tools") {
            return Err(missing());
        }
        let item = self
            .contributions
            .get(kind, id, data["plugin_id"].as_str())
            .ok_or_else(missing)?;
        let plugin = required(&item, "plugin_id")?;
        let (peer, _) = self
            .owners
            .get(&(kind.into(), plugin.into(), id.into()))
            .ok_or_else(missing)?;
        Ok(Callback {
            peer: *peer,
            plugin: plugin.into(),
            id: id.into(),
            service: None,
            owner: format!("plugin:{plugin}"),
        })
    }
}

fn event_for_peer(event: &str, payload: &Value, native: bool) -> Value {
    if event.starts_with("config.") || event.starts_with("settings.") {
        return policy::config_event(payload);
    }
    if native {
        return payload.clone();
    }
    let mut view = redact_secrets(payload.clone());
    if payload["key"].as_str().is_some_and(is_sensitive_key) && payload.get("value").is_some() {
        view["value"] = json!({"__bandoripet_secret_value__":true});
    }
    view
}

impl Supervisor {
    pub fn contributions_changed(self: &Rc<Self>) {
        if self.closing.get() {
            return;
        }
        let mut routes = self.routes.borrow_mut();
        routes.chat_generation = routes.chat_generation.wrapping_add(1);
        drop(routes);
        if self.contributions_pending.replace(true) {
            return;
        }
        let host = self.clone();
        tokio::task::spawn_local(async move {
            // An activation can register many controls and callbacks. Components
            // always fetch the current snapshot, so one invalidation is enough.
            tokio::time::sleep(Duration::from_millis(16)).await;
            host.contributions_pending.set(false);
            if !host.closing.get() {
                host.invalidate_windows();
            }
        });
    }
    fn invalidate_windows(self: &Rc<Self>) {
        for peer in self.peers.borrow().values().filter(|p| p.component) {
            if peer
                .notify("component.contributions.changed", json!({}))
                .is_err()
            {
                peer.close();
            }
        }
        self.inform("component.contributions.changed", json!({}));
    }
    pub fn notify(&self, event: &str, payload: &Value, only: Option<&str>) {
        if event == "app.shutdown"
            && std::mem::replace(&mut self.routes.borrow_mut().shutdown_announced, true)
        {
            return;
        }
        if event == "app.started" {
            self.routes.borrow_mut().started = Some(payload.clone());
        }
        let list = self.routes.borrow().subscriptions(event);
        for callback in list {
            let Some(peer) = self.peers.borrow().get(&callback.peer).cloned() else {
                continue;
            };
            if only.is_some_and(|id| id != peer.identity) {
                continue;
            }
            if event == "app.started" && !self.workers.borrow().ready(&peer.identity) {
                continue;
            }
            let data = event_for_peer(event, payload, peer.component);
            let params =
                json!({"plugin_id":callback.plugin,"callback_id":callback.id,"payload":data});
            if peer.notify_callback(params).is_err() {
                peer.close();
            }
        }
    }
    async fn invoke(&self, cb: &Callback, payload: Value, wait: Duration) -> Result<Value> {
        let peer = self
            .peers
            .borrow()
            .get(&cb.peer)
            .cloned()
            .ok_or(Error::Disconnected)?;
        if peer.handling.get() > 0 {
            return Err(Error::Busy);
        }
        let result = if cb.plugin.is_empty() {
            peer.call(
                "component.service.invoke",
                json!({"service":cb.service,"payload":payload}),
                wait,
            )
            .await
        } else {
            peer.call(
                "callback.invoke",
                json!({"plugin_id":cb.plugin,"callback_id":cb.id,"payload":payload}),
                wait,
            )
            .await
        };
        if matches!(result, Err(Error::Timeout)) && !peer.component {
            peer.close();
            self.disconnect_worker(&peer.identity, peer.key);
        }
        result
    }
    pub async fn invoke_contribution(&self, params: &Value) -> Result<Value> {
        let callback = self.routes.borrow().contribution(params)?;
        self.invoke(&callback, params["payload"].clone(), HANDLER)
            .await
    }
    pub async fn dispatch(&self, event: &str, mut current: Value) -> Result<Value> {
        if current.is_null() {
            current = json!({});
        }
        if !current.is_object() {
            return Err(Error::invalid("Event payload must be an object"));
        }
        let mut errors = Vec::new();
        let mut cancelled = false;
        let mut reason = String::new();
        let subscriptions = self.routes.borrow().subscriptions(event);
        for callback in subscriptions {
            let native = self
                .peers
                .borrow()
                .get(&callback.peer)
                .is_some_and(|p| p.component);
            let payload = event_for_peer(event, &current, native);
            let result = match self.invoke(&callback, payload.clone(), HOOK).await {
                Ok(v) if v.is_null() => continue,
                Ok(v) if v.is_object() => v,
                Ok(_) => {
                    errors.push(
                        json!({"plugin_id":callback.plugin,"error":"Expected an object or null"}),
                    );
                    continue;
                }
                Err(e) => {
                    errors.push(json!({"plugin_id":callback.plugin,"error":e.code()}));
                    continue;
                }
            };
            if result["patch"].is_object() {
                let candidate = merge_patch(payload, result["patch"].clone());
                let mut next = if native {
                    candidate
                } else {
                    restore_secrets(candidate, &current)
                };
                if event == "config.write.before" {
                    if !current["key"].as_str().is_some_and(policy::editable) {
                        next["key"] = current["key"].clone();
                        next["value"] = current["value"].clone();
                    } else if !next["key"].as_str().is_some_and(policy::editable) {
                        next["key"] = current["key"].clone();
                    }
                }
                current = next;
            }
            if result["action"]
                .as_str()
                .is_some_and(|s| s.eq_ignore_ascii_case("cancel"))
            {
                cancelled = true;
                reason = result["reason"].as_str().unwrap_or_default().to_owned();
                break;
            }
        }
        Ok(
            json!({"event":event,"payload":current,"cancelled":cancelled,"reason":reason,"errors":errors}),
        )
    }

    pub async fn service(
        &self,
        id: &str,
        params: &Value,
        after: bool,
        native: bool,
        grants: &Value,
    ) -> Result<Value> {
        let service = required(params, "service")?;
        let next = after.then(|| format!("plugin:{id}"));
        let callback = {
            let routes = self.routes.borrow();
            let handle = routes
                .services
                .resolve(service, next.as_deref())
                .ok_or_else(|| Error::remote("service_not_found", "No callable plugin service"))?;
            for name in routes.services.required_permissions(service) {
                require_permission(id, native, grants, &name)?;
            }
            if handle == 0 {
                None
            } else {
                Some(routes.callbacks.get(&handle).cloned().ok_or_else(denied)?)
            }
        };
        let payload = &params["payload"];
        let key = payload["key"].as_str().unwrap_or_default();
        let secrets_read = permission_allowed(grants, "secrets.read");
        let read = if service == "config.get" {
            Some(policy::read_request(payload, secrets_read)?)
        } else {
            None
        };
        if service == "config.set" {
            crate::check_operation(service, payload)?;
        } else if service == "ipc.broadcast" {
            let line = payload["line"]
                .as_str()
                .ok_or_else(|| Error::invalid("Expected an IPC line"))?;
            policy::check_broadcast(line)?;
        }
        let result = if let Some(callback) = callback {
            let component = self
                .peers
                .borrow()
                .get(&callback.peer)
                .is_some_and(|p| p.component);
            let data = if service.starts_with("config.") {
                event_for_peer(service, payload, component)
            } else {
                payload.clone()
            };
            self.invoke(&callback, data, HANDLER).await?
        } else if let Some(request) = read {
            self.core(service, request).await?
        } else if service == "app.info" {
            json!({"name":"BandoriPet","version":self.options.app_version,"safe_mode":self.options.safe_mode,"component":"main","plugin_api":"1.0"})
        } else if service == "config.set" {
            let before = self
                .dispatch(
                    "config.write.before",
                    json!({"key":key,"value":payload["value"]}),
                )
                .await?;
            if before["cancelled"] == true {
                return Ok(json!({"ok":false,"cancelled":true,"reason":before["reason"]}));
            }
            let patch = &before["payload"];
            let name = patch["key"]
                .as_str()
                .filter(|s| policy::editable(s))
                .unwrap_or(key);
            let value = &patch["value"];
            let saved = self
                .core("config.set", json!({"key":name,"value":value}))
                .await?;
            self.notify(
                "config.written",
                &json!({"key":name,"saved":saved["ok"]==true}),
                None,
            );
            saved
        } else if service == "ipc.broadcast" {
            let line = payload["line"]
                .as_str()
                .ok_or_else(|| Error::invalid("ipc.broadcast requires a line"))?;
            let mut end = line.len().min(65_535);
            while !line.is_char_boundary(end) {
                end -= 1;
            }
            self.core(service, json!({"line":&line[..end]})).await?
        } else {
            self.core(service, payload.clone()).await?
        };
        Ok(if service == "config.get" && !secrets_read {
            policy::public_value(key, result)
        } else {
            result
        })
    }
}
