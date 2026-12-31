use crate::{
    api,
    children::{Children, Kind, Token},
    config::Store,
    models::{Model, Models},
    paths::{nonce, Install},
    windows::Windows,
};
use anyhow::{ensure, Context, Result};
use pet_ipc::router::{Router, DEFAULT_SLOTS};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::mpsc;

mod placements;

pub enum Event {
    Tray(pet_platform::tray::Action),
    Service(pet_services::Event),
    Plugin(crate::plugins::Call),
    Contributions(Value, Value),
    PluginChat(Token, crate::plugin_chat::PluginReply),
    RadialAction(String, u64, String),
    Router,
    #[cfg(windows)]
    RepairLogin,
    Line(Token, String),
    Exited(Token, bool, bool),
    PipeError(Token),
    Request(String),
    Response(Option<Token>, u64, u64, Value),
    Stop,
}

pub struct Role {
    // Stable renderer slot also controls which pet may recover a dead owner.
    index: usize,
    pub model: Model,
    pub instance: String,
    pub id: Token,
    pub mode: String,
    pub visible: bool,
    pub pressed: bool,
    pub music: bool,
}

struct Retry {
    when: Instant,
    model: Model,
    index: usize,
}
pub struct Runtime {
    pub jobs: crate::api::Jobs,
    pub tx: mpsc::Sender<Event>,
    pub plugins: Option<pet_plugin_host::PluginHost>,
    pub plugin_chat_state: crate::plugin_chat::PluginChatState,
    pub bridge: crate::services::Bridge,
    pub install: Install,
    pub router: Arc<Router>,
    pub children: Children,
    pub config: Store,
    pub models: Models,
    pub roles: Vec<Role>,
    pub windows: Windows,
    pub stopping: bool,
    escalated: bool,
    pub restart: bool,
    failures: HashMap<String, u32>,
    retries: Vec<Retry>,
    positions: placements::Pending,
    pub settings_peer: String,
    pub wizard: bool,
    pub launched: bool,
    pub receipts: VecDeque<(String, String)>,
    pub status: String,
    pub sequence: u64,
    pub epoch: u64,
    pub subscriptions: Vec<String>,
    pub last_import: (u64, String),
}

fn topics(cfg: &Value) -> Vec<String> {
    let mut topics = vec![
        "SETTINGS",
        "MODEL",
        "LAUNCH",
        "EXIT",
        "SCREEN_SETTINGS_QUERY",
        "OPEN_SETTINGS",
        "OUTFIT_DESCRIPTION",
        "NATIVE_EVENT",
        "CHAT_INTERACTION",
        "CONVERSATION_LEFT",
        "PEER_OFFLINE",
        "POSITION_READY",
    ];
    if cfg["compact_ai_window_enabled"] == true {
        topics.extend(["POKE_USER", "REMINDER_EVENT", "AI_EVENT", "CHAT_EVENT"]);
    }
    topics.into_iter().map(String::from).collect()
}

pub async fn run(mut install: Install) -> Result<bool> {
    let config = Store::open(install.data.join("config.json"))?;
    let mut models = Models::default();
    models.scan(&install.root, &install.data)?;
    let start = |install: &Install| {
        Router::start_temporary(
            install.paths.clone(),
            format!("main-{}", std::process::id()),
            topics(&config.value),
            DEFAULT_SLOTS,
        )
    };
    let router = Arc::new(match start(&install) {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!(%e,"retrying IPC with new session");
            install.session = nonce()?;
            install.paths = pet_ipc::paths::main_queue_paths(&install.session)?;
            start(&install)?
        }
    });
    let (tx, mut rx) = mpsc::channel(256);

    let signal = tx.clone();
    ctrlc::set_handler(move || {
        let _ = signal.blocking_send(Event::Stop);
    })?;
    let mut rt = Runtime {
        jobs: Default::default(),
        tx: tx.clone(),
        plugins: None,
        plugin_chat_state: Default::default(),
        bridge: Default::default(),
        install,
        config,
        models,
        router: router.clone(),
        children: Children::new(tx.clone(), router.clone()),
        roles: Vec::new(),
        windows: Windows::default(),
        stopping: false,
        escalated: false,
        restart: false,
        failures: HashMap::new(),
        retries: Vec::new(),
        positions: Default::default(),
        settings_peer: String::new(),
        wizard: false,
        launched: false,
        receipts: VecDeque::new(),
        status: String::new(),
        sequence: 0,
        epoch: api::now_ms(),
        subscriptions: Vec::new(),
        last_import: (0, String::new()),
    };
    let _record = pet_ipc::paths::SessionRecord::publish(&rt.install.data, &rt.install.session)?;
    if rt.install.stdio {
        rt.jobs.listen(tx.clone())?;
    }
    let notify = tx.clone();
    let waiter = std::thread::Builder::new()
        .name("IPC subscription".into())
        .spawn(move || {
            while router.wait_ready() {
                if notify.blocking_send(Event::Router).is_err() {
                    break;
                }
            }
        })?;
    let startup = rt.start();
    if startup.is_err() {
        rt.stop()
    }
    #[cfg(windows)]
    if !rt.stopping && !rt.install.safe && !rt.install.stdio && rt.install.root == rt.install.data {
        let timer = tx.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(1600)).await;
            let _ = timer.send(Event::RepairLogin).await;
        });
    }
    let mut maintenance = tokio::time::interval(Duration::from_millis(500));
    maintenance.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    while !rt.stopping || !rt.children.all.is_empty() || rt.positions.waiting() {
        tokio::select! {
            _ = tokio::time::sleep_until(rt.positions.next()), if rt.positions.waiting() => {
                rt.retry_placements();
            }
            event=rx.recv()=>if let Some(event)=event{
                if let Err(e)=rt.handle(event){tracing::error!(%e,"runtime event failed")}
            }else{rt.stop()},
            _=maintenance.tick(),if !rt.stopping=>{
                if let Err(e)=rt.maintain(){tracing::error!(%e,"maintenance failed")}
            }
        }
    }
    rx.close();
    rt.bridge.close();
    if let Some(mut host) = rt.plugins.take() {
        host.shutdown();
    }
    rt.router.close();
    if waiter.join().is_err() {
        tracing::error!("IPC listener failed")
    }
    startup?;
    ensure!(
        !rt.positions.failed_at_exit,
        "failed to save final placement"
    );
    ensure!(
        !rt.escalated || rt.restart,
        "shutdown required forced termination"
    );
    Ok(rt.restart)
}

impl Runtime {
    fn start(&mut self) -> Result<()> {
        if let Err(e) = self.refresh_tray() {
            tracing::error!(%e,"tray startup failed")
        }
        let selected = self.models.selected(&self.config.value);
        if !selected.is_empty() {
            self.replace(selected)?;
        }
        self.start_plugins()?;
        if self.roles.is_empty() {
            self.open_settings(true, None)?
        } else {
            if self.install.settings {
                self.open_settings(false, None)?
            }
            if self.install.chat || self.config.value["companion_enabled"] == true {
                if let Err(error) = self.chat(None, !self.install.chat) {
                    tracing::error!(%error, "cannot open chat at startup");
                }
            }
        }
        self.start_services()?;
        self.plugin_notify(
            "app.started",
            json!({"safe_mode":self.install.safe,"configured_models":self.roles.len()}),
        );
        Ok(())
    }
    pub fn stop(&mut self) {
        self.stop_after_reply(false);
    }

    pub fn stop_after_reply(&mut self, settings_request: bool) {
        if self.stopping {
            return;
        }
        self.stopping = true;
        self.jobs.close();
        self.plugin_notify("app.shutdown", json!({}));
        // A settings client requesting restart must observe its reply and
        // then EOF on a single FIFO. An independent SHUTDOWN frame can win
        // the race and cause it to exit before reading its own reply.
        let exclude = if settings_request {
            self.settings_peer.as_str()
        } else {
            ""
        };
        match self.router.publish("SHUTDOWN", exclude, false) {
            Ok(true) => {}
            Ok(false) => tracing::error!("shutdown broadcast could not be queued"),
            Err(e) => tracing::error!(%e,"shutdown broadcast failed"),
        }
        self.close_radial();
        self.children.shutdown();
    }
    pub fn publish(&self, line: &str) -> Result<()> {
        ensure!(self.router.publish(line, "", false)?, "IPC publish failed");
        Ok(())
    }
    pub fn position(&self, instance: &str) -> Value {
        self.router
            .position(instance)
            .ok()
            .flatten()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or(Value::Null)
    }
    pub fn pets(&self) -> Value {
        Value::Array(self.roles.iter().map(|r|json!({"character":r.model.character,"costume":r.model.costume,"instance":r.instance,"position":self.position(&r.instance),"mode":r.mode,"visible":r.visible,"pressed":r.pressed})).collect())
    }
    pub fn control(&self, character: &str, command: &str, mut data: Value) -> Result<()> {
        let r = self
            .roles
            .iter()
            .find(|r| r.model.character == character)
            .context("character not active")?;
        ensure!(data.is_object(), "expected control object");
        data["character"] = json!(character);
        data["instance"] = json!(r.instance);
        data["command"] = json!(command);
        self.publish(&format!("NATIVE_CONTROL\t{data}"))
    }
    fn spawn_role(&mut self, model: Model, index: usize, previous: Option<Token>) -> Result<Role> {
        let mut cmd = self.install.native("bandori-pet-native")?;
        cmd.arg("--config")
            .arg(self.install.data.join("config.json"))
            .arg("--index")
            .arg(index.to_string())
            .arg("--character")
            .arg(&model.character)
            .arg("--costume")
            .arg(&model.costume)
            .arg("--model-path")
            .arg(&model.path);
        if !self.install.stdio && index == 0 {
            let args = self.install.restart_args();
            let args: Option<Vec<_>> = args.iter().map(|arg| arg.to_str()).collect();
            let exe = std::env::current_exe()?;
            if let (Some(exe), Some(args)) = (exe.to_str(), args) {
                cmd.arg("--restart-command")
                    .arg(serde_json::to_string(&(exe, args))?);
            } else {
                tracing::warn!("renderer recovery requires UTF-8 installation paths");
            }
        }
        let id = match previous {
            Some(token) => self
                .children
                .stage_pet(model.character.clone(), cmd, token)?,
            None => self
                .children
                .spawn(Kind::Pet(model.character.clone()), cmd)?,
        };
        let instance = format!("native-pet-{}", self.children.all[&id].pid);
        if let Err(e) = self.router.own_pet(
            instance.clone(),
            model.character.clone(),
            model.costume.clone(),
        ) {
            self.children.retire(id, Duration::ZERO);
            return Err(e.into());
        }
        Ok(Role {
            index,
            model,
            instance,
            id,
            mode: String::new(),
            visible: false,
            pressed: false,
            music: true,
        })
    }

    fn release_roles(&mut self, roles: Vec<Role>, close_windows: bool) {
        for r in roles {
            self.positions.retire(r.id);
            if close_windows {
                if let Err(e) = self.retire_ui(&r.model.character) {
                    tracing::warn!(%e, "retiring a pet window failed");
                }
            }
            let data =
                json!({"character":r.model.character,"instance":r.instance,"command":"shutdown"});
            if let Err(e) = self.publish(&format!("NATIVE_CONTROL\t{data}")) {
                tracing::warn!(%e,"pet shutdown failed")
            }
            self.children.retire(r.id, Duration::from_millis(1200));
            if let Err(e) = self.router.retire_pet(&r.instance, true) {
                tracing::error!(%e,"retiring a renderer route failed");
            }
        }
    }

    fn replace(&mut self, models: Vec<Model>) -> Result<()> {
        ensure!(!self.stopping, "stopping");
        // Keep the live generation and its UI until all OS handles and IPC
        // routes have been acquired. No other owner event can interleave here.
        let mut next = Vec::with_capacity(models.len());
        for (index, model) in models.into_iter().enumerate() {
            let previous = self
                .roles
                .iter()
                .find(|r| r.model.character == model.character)
                .map(|r| r.id);
            match self.spawn_role(model, index, previous) {
                Ok(role) => next.push(role),
                Err(error) => {
                    self.release_roles(next, false);
                    return Err(error);
                }
            }
        }
        self.failures.clear();
        self.retries.clear();
        let old = std::mem::replace(&mut self.roles, next);
        self.release_roles(old, true);
        Ok(())
    }
    pub fn reload_pets(&mut self) -> Result<()> {
        self.refresh_models(false)
    }
    pub fn rescan_pets(&mut self) -> Result<()> {
        // Legacy character/costume fallback is derived from the live catalog.
        // An explicit rescan after uninstalling it clears that instance. A
        // transaction or an explicit models[] generation is all-or-nothing.
        let fallback = self.config.value["models"]
            .as_array()
            .is_some_and(Vec::is_empty);
        self.refresh_models(fallback)
    }
    fn refresh_models(&mut self, allow_missing_fallback: bool) -> Result<()> {
        self.models.scan(&self.install.root, &self.install.data)?;
        let selected = self.models.selected(&self.config.value);
        if !allow_missing_fallback && (!self.roles.is_empty() || !self.retries.is_empty()) {
            self.models.validate_selection(&self.config.value)?;
            ensure!(
                !selected.is_empty(),
                "no installed pet matches the selection"
            );
        }
        self.replace(selected)
    }

    pub fn check_selection(&mut self, patch: &serde_json::Map<String, Value>) -> Result<()> {
        if !["models", "character", "costume"]
            .iter()
            .any(|k| patch.get(*k).is_some())
        {
            return Ok(());
        }
        let selection = json!({
            "models": patch.get("models").unwrap_or(&self.config.value["models"]),
            "character": patch.get("character").unwrap_or(&self.config.value["character"]),
            "costume": patch.get("costume").unwrap_or(&self.config.value["costume"]),
        });
        if self.models.validate_selection(&selection).is_err() {
            // A user may just have installed a new costume from Settings.
            self.models.scan(&self.install.root, &self.install.data)?;
            self.models.validate_selection(&selection)?;
        }
        if !self.roles.is_empty() || !self.retries.is_empty() {
            ensure!(
                !self.models.selected(&selection).is_empty(),
                "empty model selection"
            );
            self.install.executable("bandori-pet-native")?;
        }
        Ok(())
    }

    pub fn apply(
        &mut self,
        patch: Value,
        expected: Option<&Value>,
        import: bool,
        source: &str,
    ) -> Result<()> {
        ensure!(!self.stopping, "stopping");
        if !import {
            self.check_selection(patch.as_object().context("expected patch")?)?;
        }
        let (delta, _) = self.commit_client(patch, expected, import)?;
        self.committed(delta, import, source)
    }

    pub fn commit_client(
        &mut self,
        patch: Value,
        expected: Option<&Value>,
        import: bool,
    ) -> Result<(Value, Value)> {
        let change = self.config.commit_patch(patch, expected, import)?;
        if change.rollback.is_some()
            && self.config.selection_changed
            && (!self.roles.is_empty() || !self.retries.is_empty())
        {
            if let Err(start_error) = self.reload_pets() {
                match self.config.rollback(&change) {
                    Ok(delta) if delta != json!({}) => {
                        if let Err(error) = self.committed(delta, false, "") {
                            tracing::error!(%error, "could not propagate concurrent changes after rollback");
                        }
                    }
                    Ok(_) => {}
                    Err(error) => {
                        tracing::error!(%error, "renderer launch failed and the selection could not be rolled back")
                    }
                }
                return Err(start_error);
            }
            self.config.selection_changed = false;
        }
        Ok((change.delta, change.accepted))
    }

    pub fn apply_service(&mut self, patch: Value, expected: &Value) -> Result<()> {
        ensure!(!self.stopping, "stopping");
        let delta = self.config.service_patch(patch, expected)?;
        self.committed(delta, false, "")
    }
    pub fn committed(&mut self, patch: Value, import: bool, source: &str) -> Result<()> {
        let publication = self.broadcast_patch(&patch, import, source);
        self.sync_committed(&patch)?;
        publication
    }

    pub fn committed_settings(
        &mut self,
        delta: Value,
        accepted: Value,
        import: bool,
        source: &str,
    ) {
        // Disk commit already succeeded. Never tell Qt to retry a confirmed
        // import just because refreshing a consumer failed afterwards.
        if let Some(fields) = delta.as_object() {
            let external: serde_json::Map<_, _> = fields
                .iter()
                .filter(|(key, _)| accepted.get(*key).is_none())
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            if !external.is_empty() {
                if let Err(error) = self.broadcast_patch(&Value::Object(external), false, "") {
                    tracing::error!(%error, "concurrent settings notification failed");
                }
            }
        }
        if let Err(error) = self.broadcast_patch(&accepted, import, source) {
            tracing::error!(%error, "settings saved but broadcast failed");
        }
        if let Err(error) = self.sync_committed(&delta) {
            tracing::error!(%error, "settings saved but component refresh failed");
        }
    }

    fn broadcast_patch(&self, patch: &Value, import: bool, source: &str) -> Result<()> {
        let keys = || -> Result<Value> {
            Ok(json!(patch
                .as_object()
                .context("expected patch")?
                .keys()
                .collect::<Vec<_>>()))
        };
        let mut update = if import {
            keys()?
        } else {
            self.config.public_delta(patch)
        };
        let mut line = format!("SETTINGS\t{update}");
        // A control frame contains an escaped JSON string, sender and
        // exclusion. Send invalidation keys for large fields. Consumers
        // already read the committed file for imports and secret settings.
        if line.len() > (pet_ipc::router::SLOT_BYTES as usize - 4096) / 2 && update.is_object() {
            update = keys()?;
            line = format!("SETTINGS\t{update}");
        }
        let sent = self.router.publish(&line, source, true);
        self.emit(
            "configuration.changed",
            json!({"revision":self.config.revision,"changes":update}),
        );
        ensure!(sent?, "settings broadcast failed");
        Ok(())
    }

    fn sync_committed(&mut self, patch: &Value) -> Result<()> {
        self.router.subscribe(topics(&self.config.value))?;
        if patch["screen_awareness_enabled"] == false {
            self.withdraw_screens(|_, _, _| true);
        } else if [
            "pov_mode",
            "pov_role_character",
            "active_user_profile",
            "user_profiles",
            "user_name",
        ]
        .iter()
        .any(|k| patch.get(*k).is_some())
        {
            let active = pet_agent::user_key(&self.config.value);
            self.withdraw_screens(|_, user, _| user != active);
        }
        if (!self.roles.is_empty() || !self.retries.is_empty()) && self.config.selection_changed {
            self.reload_pets()?;
        }
        if let Some(service) = &self.bridge.services {
            service.reload(self.config.value.clone());
        }
        if ["language", "revue_theme", "character", "global_hotkeys"]
            .iter()
            .any(|k| patch.get(k).is_some())
        {
            self.refresh_tray()?;
        }
        if let Some(id) = self.children.find(&Kind::Chat) {
            self.plugin_chat_refresh(id);
        }
        if let Err(error) = self.sync_windows(patch) {
            tracing::error!(%error, "settings saved but component refresh failed");
        }
        self.facts();
        Ok(())
    }
    fn defer_restart(&mut self, model: Model, index: usize) {
        let n = self.failures.entry(model.character.clone()).or_default();
        if *n >= 3 {
            tracing::error!("pet crash limit reached");
            return;
        }
        let delay = Duration::from_millis(250 << *n);
        *n += 1;
        self.retries.push(Retry {
            when: Instant::now() + delay,
            model,
            index,
        });
    }

    fn maintain(&mut self) -> Result<()> {
        let now = Instant::now();
        while let Some(idx) = self.retries.iter().position(|r| now >= r.when) {
            let retry = self.retries.remove(idx);
            match self.spawn_role(retry.model.clone(), retry.index, None) {
                Ok(role) => {
                    let slot = self.roles.partition_point(|r| r.index < role.index);
                    self.roles.insert(slot, role);
                }
                Err(error) => {
                    tracing::error!(%error, "failed to relaunch a pet");
                    self.defer_restart(retry.model, retry.index);
                }
            }
        }
        if self.config.changed() {
            let changes = self.config.reload()?;
            if changes != json!({}) {
                self.committed(changes, false, "")?
            }
        }
        self.expire_requests();
        self.check_windows()?;
        Ok(())
    }
    fn drain(&mut self) -> Result<()> {
        for (sender, line) in self.router.drain()? {
            if let Err(e) = self.business(&sender, &line) {
                tracing::warn!(%e,"business event rejected")
            }
        }
        Ok(())
    }
    fn handle(&mut self, event: Event) -> Result<()> {
        match event {
            Event::Stop => self.stop(),
            Event::Response(owner, id, stamp, value) => {
                self.complete_request(owner, id, stamp, value)
            }
            Event::Service(evt) => self.service(evt)?,
            Event::Tray(action) => self.tray_action(action)?,
            Event::Plugin(call) => self.plugin_call(call),
            Event::Contributions(tray, radial) if !self.stopping => {
                self.contributions(tray, radial)?
            }
            Event::PluginChat(id, reply) if !self.stopping => self.plugin_chat_result(id, reply)?,
            Event::RadialAction(name, request, action) if !self.stopping => {
                self.approved_action(&name, request, &action)?
            }
            Event::PluginChat(..) | Event::Contributions(..) | Event::RadialAction(..) => {}
            Event::Router => self.drain()?,
            #[cfg(windows)]
            Event::RepairLogin => {
                if !self.stopping && self.config.value["auto_start"] == true {
                    let exe = std::env::current_exe()?;
                    let root = self.install.root.clone();
                    tokio::task::spawn_blocking(move || {
                        match pet_platform::repair_auto_start(&exe, &root) {
                            Ok(true) => tracing::info!("repaired legacy login command"),
                            Ok(false) => {}
                            Err(error) => tracing::warn!(%error, "login command check failed"),
                        }
                    });
                }
            }
            Event::PipeError(id) => self.children.retire(id, Duration::ZERO),
            Event::Line(id, line) => {
                if !self.stopping {
                    self.child_line(id, &line)?
                }
            }
            Event::Request(line) => {
                if !self.stopping {
                    self.request(&line, None)
                }
            }
            Event::Exited(id, success, forced) => {
                if let Err(e) = self.drain() {
                    tracing::error!(%e,"final IPC sync failed")
                }
                let Some(c) = self.children.reap(id, forced) else {
                    return Ok(());
                };
                if !c.ready
                    && c.active()
                    && !self.stopping
                    && matches!(c.kind, Kind::Chat | Kind::Compact)
                {
                    tracing::error!(
                        component = c.kind.name(),
                        "child exited before startup handshake"
                    );
                }
                if forced {
                    self.escalated |= self.stopping;
                    tracing::warn!(
                        pid = c.pid,
                        component = c.kind.name(),
                        "forced child termination"
                    );
                }
                tracing::info!(pid = c.pid, success, forced, "reaped");
                self.emit(
                    "process.exited",
                    json!({"pid":c.pid,"kind":c.kind.name(),"success":success,"forced":forced}),
                );
                self.jobs.disconnect(id);
                self.bridge.retire(id, &c.kind);
                if let Some(index) = self.roles.iter().position(|r| r.id == id) {
                    let role = self.roles.remove(index);
                    self.router.retire_pet(&role.instance, false)?;
                    if !self.stopping {
                        self.retire_ui(&role.model.character)?;
                        self.sync_music()?;
                    }
                    if !self.stopping
                        && (c.startup_expired || (c.active() && (!success || !c.ready)))
                    {
                        if c.ready && c.started.elapsed() > Duration::from_secs(60) {
                            self.failures.remove(&role.model.character);
                        }
                        self.defer_restart(role.model, role.index);
                    }
                } else {
                    self.window_exited(id, &c)?
                }
                if !self.stopping {
                    self.facts()
                }
            }
        }
        Ok(())
    }
    fn business(&mut self, sender: &str, line: &str) -> Result<()> {
        let (kind, raw) = line.split_once('\t').unwrap_or((line, ""));
        if kind == "NATIVE_EVENT" {
            let Some(r) = self.roles.iter().find(|r| r.instance == sender) else {
                return Ok(());
            };
            let mut evt: Value = serde_json::from_str(raw)?;
            if evt["character"] != r.model.character || evt["costume"] != r.model.costume {
                return Ok(());
            }
            // Older peers can omit instance. Only the currently owned sender
            // is authoritative, including for subsequent event subscribers.
            evt["instance"] = json!(sender);
            let char = r.model.character.clone();
            if evt["event"] == "placement" {
                let pending = placements::Update::new(r, evt["data"].take())?;
                return self.record_placement(pending);
            }
            if !self.stopping {
                self.native_event(&char, &evt)?;
            }
        } else if !self.stopping {
            match kind {
                "PEER_POS" | "POSITION_READY" => {
                    // The router wakes the owner only on the first position or
                    // a readiness change. Compact follows the full stream itself.
                    self.facts();
                    if let Some(role) = self.roles.iter().find(|r| r.instance == sender) {
                        self.position_compact(&role.model.character.clone())?;
                    }
                }
                "PEER_OFFLINE" | "CHAT_INTERACTION" => self.facts(),
                "CONVERSATION_LEFT" => {
                    let (user, name, conversation): (String, String, Option<i64>) =
                        serde_json::from_str(raw)?;
                    self.withdraw_screens(|n, u, id| n == name && u == user && id == conversation);
                    self.facts();
                }
                "OUTFIT_DESCRIPTION" => {
                    let Some(role) = self.roles.iter().find(|r| r.instance == sender) else {
                        return Ok(());
                    };
                    let entry: Value = serde_json::from_str(raw)?;
                    ensure!(
                        entry["character"] == role.model.character
                            && entry["costume"] == role.model.costume,
                        "obsolete outfit"
                    );
                    ensure!(
                        self.bridge
                            .services
                            .as_ref()
                            .is_some_and(|s| s.outfit_description(sender, entry)),
                        "outfit description queue unavailable"
                    );
                }
                "OPEN_SETTINGS" => self.open_settings(false, raw.strip_prefix("costumes\t"))?,
                "SETTINGS"
                | "MODEL"
                | "LAUNCH"
                | "EXIT"
                | "SCREEN_SETTINGS_QUERY"
                | "SETTINGS_DRAINED" => self.shared_settings(sender, kind, raw)?,
                "AI_EVENT" | "CHAT_EVENT" | "POKE_USER" | "REMINDER_EVENT" => {
                    self.overlay_event(kind, serde_json::from_str(raw)?)?
                }
                _ => {}
            }
        }
        Ok(())
    }
}
