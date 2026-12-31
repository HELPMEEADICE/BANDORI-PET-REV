use crate::{
    admin::Administration,
    error::{denied, failed_job, method_unknown, required},
    process::Workers,
    routes::Routes,
    transport::{self, Listener, Peer},
    Command, Error, PluginOptions, Result, Service,
};
use pet_plugin_core::{Sessions, TemporaryFiles};
use serde_json::{json, Value};
use std::{
    cell::{Cell, RefCell},
    collections::HashMap,
    rc::Rc,
    sync::Arc,
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;
use tokio::{
    sync::{mpsc, oneshot, Semaphore},
    task::{spawn_blocking, spawn_local},
    time::timeout,
};

/// All mutable registry access lives on this single-threaded LocalSet. No
/// registry borrow is held while invoking another component or plugin.
pub struct Supervisor {
    listener: Option<Listener>,
    endpoint: String,
    token: String,
    pub options: PluginOptions,
    pub closing: Cell<bool>,
    pub sessions: RefCell<Sessions>,
    pub peers: RefCell<HashMap<u64, Rc<Peer>>>,
    pub routes: RefCell<Routes>,
    pub workers: RefCell<Workers>,
    pub temporary: RefCell<TemporaryFiles>,
    pub admin: Administration,
    service: Service,
    services: Arc<Semaphore>,
    pub requests: Arc<Semaphore>,
}

impl Supervisor {
    pub fn new(options: PluginOptions, token: String, service: Service) -> Result<Self> {
        if options.app_version.is_empty() || options.home.as_os_str().is_empty() {
            return Err(Error::invalid("Plugin home and app version are required"));
        }
        let listener = Listener::bind()?;
        Ok(Self {
            endpoint: listener.endpoint.clone(),
            listener: Some(listener),
            token,
            options,
            service,
            closing: Cell::new(false),
            sessions: RefCell::default(),
            peers: RefCell::default(),
            workers: RefCell::default(),
            routes: RefCell::default(),
            temporary: RefCell::default(),
            admin: Administration::default(),
            services: Arc::new(Semaphore::new(32)),
            requests: Arc::new(Semaphore::new(128)),
        })
    }

    pub fn endpoint(&self) -> &str {
        &self.endpoint
    }

    pub async fn run(
        mut self,
        mut commands: mpsc::Receiver<Command>,
        mut stop: oneshot::Receiver<()>,
    ) {
        let Some(mut listener) = self.listener.take() else {
            return;
        };
        let host = Rc::new(self);
        let init = host.clone();
        spawn_local(async move {
            if let Err(e) = init.start_enabled().await {
                tracing::error!(code = e.code(), "Could not initialize installed plugins");
            }
            init.admin.loaded.set(true);
            init.admin.initialized.notify_waiters();
        });
        let connections = Arc::new(Semaphore::new(128));
        let mut key: u64 = 0;
        loop {
            tokio::select! {
                biased;
                _ = &mut stop => break,
                accepted = listener.accept() => {
                    let stream = match accepted {
                        Ok(s) => s,
                        Err(e) => {
                            tracing::error!(code=e.code(),"Plugin listener stopped");
                            break;
                        }
                    };
                    let Ok(permit) = connections.clone().try_acquire_owned() else {continue;};
                    let host = host.clone();
                    key = key.wrapping_add(1);
                    spawn_local(async move {
                        let _permit = permit;
                        if let Err(e) = transport::connection(host,key,stream).await {
                            tracing::debug!(code=e.code(),"Plugin connection closed");
                        }
                    });
                }
                command = commands.recv() => {
                    let Some(command) = command else { break; };
                    let host = host.clone();
                    let Ok(permit) = host.requests.clone().try_acquire_owned() else {
                        if let Some(tx) = command.reply { tx.send(Err(Error::Busy)); }
                        continue;
                    };
                    spawn_local(async move {
                        let _permit = permit;
                        let result = if Instant::now() >= command.deadline { Err(Error::Timeout) }
                            else if let Some(method)=command.method.strip_prefix("chat.") {
                                tokio::time::timeout_at(command.deadline.into(),host.chat(method,command.params)).await
                                    .unwrap_or(Err(Error::Timeout))
                            } else {host.component(None,&command.method,command.params).await};
                        if let Some(tx) = command.reply { tx.send(result); }
                    });
                }
            }
        }
        host.closing.set(true);
        commands.close();
        host.notify("app.shutdown", &json!({}), None);
        host.shutdown_workers().await;
        for peer in host.peers.borrow().values() {
            peer.close();
        }
    }

    pub fn authenticate(&self, key: u64, data: &Value) -> Result<(bool, String)> {
        let role = required(data, "role")?;
        let supplied = required(data, "token")?;
        let failure = || Error::remote("auth_failed", "Plugin RPC authentication failed");
        let identity = match role {
            "plugin" => {
                let id = required(data, "plugin_id")?;
                if !self.workers.borrow().verify(id, supplied) {
                    return Err(failure());
                }
                id
            }
            "component" => {
                let identity = required(data, "component")?;
                let valid = if identity.starts_with("native:") {
                    self.workers.borrow().verify(identity, supplied)
                } else {
                    bool::from(self.token.as_bytes().ct_eq(supplied.as_bytes()))
                };
                if !valid {
                    return Err(failure());
                }
                identity
            }
            _ => return Err(failure()),
        };
        self.sessions.borrow_mut().register(key, role, identity)?;
        Ok((role == "component", identity.to_owned()))
    }
    pub fn connected(&self, peer: Rc<Peer>) {
        if !peer.component {
            if let Some(old) = self.worker_peer(&peer.identity) {
                old.close();
            }
        }
        if !peer.component || peer.identity.starts_with("native:") {
            self.workers.borrow_mut().bind(&peer.identity, peer.key);
        }
        self.peers.borrow_mut().insert(peer.key, peer);
    }
    pub fn worker_peer(&self, id: &str) -> Option<Rc<Peer>> {
        self.peers
            .borrow()
            .values()
            .filter(|p| !p.component && p.identity == id)
            .max_by_key(|p| p.key)
            .cloned()
    }
    pub fn disconnected(self: &Rc<Self>, peer: &Peer) {
        self.peers.borrow_mut().remove(&peer.key);
        self.sessions.borrow_mut().disconnect(peer.key);
        self.routes.borrow_mut().remove_peer(peer.key);
        if !peer.component || peer.identity.starts_with("native:") {
            self.disconnect_worker(&peer.identity, peer.key);
        }
        self.contributions_changed();
    }

    pub async fn core(&self, method: &str, params: Value) -> Result<Value> {
        if self.closing.get() {
            return Err(Error::Disconnected);
        }
        let permit = self
            .services
            .clone()
            .try_acquire_owned()
            .map_err(|_| Error::Busy)?;
        let callback = self.service.clone();
        let name = method.to_owned();
        timeout(
            Duration::from_secs(10),
            spawn_blocking(move || {
                let _permit = permit;
                callback(&name, params).map_err(|e| Error::remote("handler_error", e))
            }),
        )
        .await
        .map_err(|_| Error::Timeout)?
        .map_err(failed_job)?
    }
    pub fn inform(self: &Rc<Self>, method: &'static str, params: Value) {
        if self.closing.get() {
            return;
        }
        let host = self.clone();
        spawn_local(async move {
            if let Err(e) = host.core(method, params).await {
                tracing::debug!(
                    method,
                    code = e.code(),
                    "Plugin runtime notification not delivered"
                );
            }
        });
    }

    pub async fn handle(
        self: &Rc<Self>,
        peer: Rc<Peer>,
        method: &str,
        params: Value,
    ) -> Result<Value> {
        let _limit = self
            .requests
            .clone()
            .try_acquire_owned()
            .map_err(|_| Error::Busy)?;
        if !params.is_object() {
            return Err(Error::invalid("Expected an object"));
        }
        if peer.component {
            let capability = if matches!(method, "component.plugin.call" | "component.plugin.event")
            {
                required(&params, "method")?
            } else {
                method
            };
            self.sessions
                .borrow()
                .authorize(peer.key, "component", capability)?;
            return self.component(Some(peer), method, params).await;
        }
        let id = self
            .sessions
            .borrow()
            .authorize(peer.key, "plugin", method)?;
        match method {
            "plugin.ready" => self.ready(&id),
            "plugin.fault" => {
                self.record_fault(&id, "Plugin reported an execution failure")
                    .await?
            }
            "log.write" => self.log(&id, &params).await?,
            _ => {
                struct Busy<'a>(&'a Peer);
                impl Drop for Busy<'_> {
                    fn drop(&mut self) {
                        self.0.handling.set(self.0.handling.get() - 1);
                    }
                }
                peer.handling.set(peer.handling.get() + 1);
                let _handling = Busy(&peer);
                return self.plugin(&peer, &id, method, params, false).await;
            }
        }
        Ok(json!({"ok":true}))
    }

    async fn component(
        self: &Rc<Self>,
        peer: Option<Rc<Peer>>,
        method: &str,
        params: Value,
    ) -> Result<Value> {
        if self.closing.get()
            && !matches!(method, "component.plugin.call" | "component.plugin.event")
        {
            return Err(Error::Disconnected);
        }
        if !params.is_object() {
            return Err(Error::invalid("Expected an object"));
        }
        match method {
            "component.native.ready" => {
                let peer = peer.ok_or_else(denied)?;
                if !peer.identity.starts_with("native:") {
                    return Err(denied());
                }
                self.ready(&peer.identity);
                Ok(json!({"ok":true}))
            }
            "component.native.operation" => {
                let peer = peer.ok_or_else(denied)?;
                let operation = required(&params, "operation")?;
                if !peer.identity.starts_with("native:")
                    || !matches!(
                        operation,
                        "app.quit"
                            | "config.get"
                            | "config.set"
                            | "windows.open_chat"
                            | "windows.open_settings"
                            | "pet.reload"
                            | "models.list"
                            | "ipc.broadcast"
                            | "pet.info"
                            | "pet.visibility.set"
                            | "radial.show_payload"
                            | "radial.close_menu"
                    )
                {
                    return Err(denied());
                }
                let payload = params.get("payload").cloned().unwrap_or_else(|| json!({}));
                self.core(operation, payload).await
            }
            "component.services.register" => self
                .routes
                .borrow_mut()
                .register_component(peer.as_deref().ok_or_else(denied)?, &params),
            "component.contributions.list" => Ok(self.routes.borrow().list(&params)),
            "component.contribution.invoke" => self.invoke_contribution(&params).await,
            "component.event.dispatch" => {
                self.dispatch(required(&params, "event")?, params["payload"].clone())
                    .await
            }
            "component.event.has_subscribers" => {
                Ok(json!(self.routes.borrow().has(required(&params, "event")?)))
            }
            "component.event.notify" => {
                self.notify(required(&params, "event")?, &params["payload"], None);
                Ok(Value::Null)
            }
            "component.plugin.call" | "component.plugin.event" => {
                let peer = peer.ok_or_else(denied)?;
                let id = required(&params, "plugin_id")?;
                let method = required(&params, "method")?;
                self.plugin(
                    &peer,
                    id,
                    method,
                    params.get("params").cloned().unwrap_or_else(|| json!({})),
                    true,
                )
                .await
            }
            _ if method.starts_with("component.plugins.") => {
                if peer.as_ref().is_some_and(|p| p.identity != "settings") {
                    return Err(denied());
                }
                self.manage(&method["component.plugins.".len()..], params)
                    .await
            }
            _ => Err(method_unknown()),
        }
    }
}
