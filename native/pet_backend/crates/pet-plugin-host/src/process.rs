use crate::{
    credential,
    error::{denied, failed_job},
    supervisor::Supervisor,
    Error, PluginOptions, Result,
};
use pet_plugin_core::{
    can_enable, grant_subset, load_state, lock_state, native_enabled, record_worker_fault,
    save_state, valid_plugin_id, Lifecycle, Manifest,
};
use serde_json::{json, Value};
use std::{
    collections::{BTreeSet, HashMap},
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::Stdio,
    rc::Rc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use subtle::ConstantTimeEq;
use tokio::{
    process::{Child, Command},
    sync::watch,
    task::{spawn_blocking, spawn_local},
    time::{sleep_until, timeout, Instant},
};

const STARTUP: Duration = Duration::from_secs(10);
const GRACE: Duration = Duration::from_millis(1200);

#[derive(Clone, Copy, Eq, PartialEq)]
enum Control {
    Starting,
    Ready,
    Grace,
    Kill,
}

struct Worker {
    pid: u32,
    token: String,
    peer: Option<u64>,
    state: watch::Sender<Control>,
    done: watch::Receiver<bool>,
    grants: Value,
    reported: Option<Instant>,
}
#[derive(Default)]
pub struct Workers {
    entries: HashMap<String, Worker>,
    lifecycle: Lifecycle,
}
impl Workers {
    pub fn ready(&self, id: &str) -> bool {
        self.lifecycle.is_ready(id)
    }
    pub fn verify(&self, id: &str, supplied: &str) -> bool {
        self.entries.get(id).is_some_and(|w| {
            !w.token.is_empty() && bool::from(w.token.as_bytes().ct_eq(supplied.as_bytes()))
        })
    }
    pub fn bind(&mut self, id: &str, key: u64) {
        if let Some(worker) = self.entries.get_mut(id) {
            worker.peer = Some(key);
        }
    }
    pub fn status(&self) -> Value {
        let mut result = serde_json::Map::new();
        for (id, worker) in &self.entries {
            result.insert(
                id.clone(),
                json!({"pid":worker.pid,"ready":self.lifecycle.is_ready(id)}),
            );
        }
        Value::Object(result)
    }
    pub fn grants(&self, id: &str, key: u64) -> Result<Value> {
        self.entries
            .get(id)
            .filter(|w| w.peer == Some(key))
            .map(|w| w.grants.clone())
            .ok_or_else(denied)
    }
}

/// Start inspectors and workers with the OS paths, runtime directories and
/// locale they need. A credential may have any name, so inherit explicitly
/// instead of matching authentication suffixes. Each caller adds its own
/// narrowly scoped RPC credentials after this step.
pub fn command(program: &Path) -> Command {
    let mut child = Command::new(program);
    child
        .env_clear()
        .kill_on_drop(true)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    child.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    #[cfg(unix)]
    child.process_group(0);
    for key in [
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "LC_NUMERIC",
        "LC_TIME",
        "TZ",
    ] {
        if let Some(value) = std::env::var_os(key) {
            child.env(key, value);
        }
    }
    child
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PYTHONUTF8", "1");
    child
}

/// A Python venv or frozen executable can be a launcher with another
/// interpreter process below it. Keep the whole tree under the worker lease.
struct ChildTree {
    child: Child,
    #[cfg(windows)]
    job: pet_process::windows::Job,
    #[cfg(unix)]
    group: libc::pid_t,
}

#[cfg(unix)]
impl Drop for ChildTree {
    fn drop(&mut self) {
        // SAFETY: the command creates a new process group led by its own
        // positive pid. The negative argument targets only this worker group.
        unsafe {
            libc::kill(-self.group, libc::SIGKILL);
        }
    }
}

fn launch(command: &mut Command) -> Result<ChildTree> {
    let child = command.spawn()?;
    #[cfg(windows)]
    let job = {
        let raw = child.raw_handle().ok_or(Error::Disconnected)?;
        // SAFETY: the local Child owns this live process HANDLE and has not
        // been awaited. Job::attach borrows it only for this call.
        unsafe { pet_process::windows::Job::attach(raw)? }
    };
    Ok(ChildTree {
        #[cfg(unix)]
        group: child
            .id()
            .and_then(|id| i32::try_from(id).ok())
            .filter(|id| *id > 1)
            .ok_or(Error::Disconnected)?,
        #[cfg(windows)]
        job,
        child,
    })
}

pub async fn validate(command: &mut Command) -> Result<std::process::ExitStatus> {
    Ok(launch(command)?.child.wait().await?)
}

fn validated_entry(options: &PluginOptions, id: &str, item: &Value) -> Result<(Manifest, PathBuf)> {
    if item["execution"] != "managed" || item["enabled"] != true || !can_enable(item) {
        return Err(denied());
    }
    let version = item["active_version"].as_str().ok_or_else(denied)?;
    let active = &item["versions"][version];
    let root = PathBuf::from(active["path"].as_str().ok_or_else(denied)?);
    let manifest = Manifest::parse(
        active["manifest"].clone(),
        &options.app_version,
        std::env::consts::OS,
        std::env::consts::ARCH,
    )?;
    if manifest.id != id
        || manifest.execution != "managed"
        || manifest.version != version
        || !grant_subset(&item["granted_permissions"], &manifest.permissions)
    {
        return Err(denied());
    }
    let canonical = root.canonicalize()?;
    let packages = options.home.join("packages").canonicalize()?;
    if !canonical.starts_with(packages)
        || !root
            .join(&manifest.entrypoints["worker"])
            .canonicalize()?
            .starts_with(&canonical)
    {
        return Err(denied());
    }
    let path = root.join("plugin.json");
    if path.metadata()?.len() > 2 << 20 {
        return Err(denied());
    }
    let actual = Manifest::from_bytes(
        &fs::read(path)?,
        &options.app_version,
        std::env::consts::OS,
        std::env::consts::ARCH,
    )?;
    if actual.id != id
        || actual.version != version
        || actual.language != manifest.language
        || actual.execution != manifest.execution
        || actual.entrypoints != manifest.entrypoints
        || actual.permissions != manifest.permissions
    {
        return Err(denied());
    }
    Ok((manifest, root))
}

impl Supervisor {
    pub async fn start_enabled(self: &Rc<Self>) -> Result<()> {
        if self.options.safe_mode {
            return Ok(());
        }
        let path = self.options.home.join("plugins.json");
        let state = spawn_blocking(move || load_state(&path))
            .await
            .map_err(failed_job)??;
        let mut native = BTreeSet::new();
        if let Some(plugins) = state["plugins"].as_object() {
            for (id, item) in plugins {
                if self.closing.get() {
                    break;
                }
                if item["enabled"] != true || !valid_plugin_id(id) {
                    continue;
                }
                if item["execution"] == "managed" {
                    if let Err(e) = self.start_worker(id, item) {
                        tracing::warn!(code = e.code(), "Managed plugin failed to start");
                        self.record_fault(id, "Worker failed to launch", true)
                            .await?;
                    }
                } else if state["native_safe_mode"] != true
                    && native_enabled(item)
                    && can_enable(item)
                {
                    let active = item["active_version"].as_str().unwrap_or_default();
                    let manifest = &item["versions"][active]["manifest"];
                    for target in ["main", "pet", "chat", "radial"] {
                        if manifest["entrypoints"][target].is_string() {
                            native.insert(target);
                        }
                    }
                }
            }
        }
        for target in native {
            if let Err(error) = self.start_native(target) {
                tracing::error!(
                    target,
                    code = error.code(),
                    "Native extension component could not start"
                );
            }
        }
        self.schedule_updates();
        Ok(())
    }

    pub fn start_worker(self: &Rc<Self>, id: &str, item: &Value) -> Result<()> {
        if self.options.safe_mode || self.closing.get() || !valid_plugin_id(id) {
            return Err(denied());
        }
        if self.workers.borrow().entries.contains_key(id) {
            return Ok(());
        }
        let (manifest, root) = validated_entry(&self.options, id, item)?;
        let mut child = match manifest.language.as_str() {
            "wasm" | "lua" => {
                let executable = if manifest.language == "wasm" {
                    &self.options.wasm_worker
                } else {
                    &self.options.lua_worker
                };
                let mut cmd = command(executable);
                cmd.arg("--run")
                    .arg(&root)
                    .arg(&manifest.entrypoints["worker"])
                    .arg(id);
                cmd
            }
            "python" => {
                let mut cmd = command(&self.options.python_worker);
                cmd.args(&self.options.python_args)
                    .arg("--plugin-id")
                    .arg(id)
                    .arg("--plugin-root")
                    .arg(&root);
                cmd
            }
            _ => return Err(denied()),
        };
        let token = credential()?;
        child.env("BANDORI_PLUGIN_RPC_TOKEN", &token);
        self.spawn(id, child, token, item["granted_permissions"].clone())
    }

    fn start_native(self: &Rc<Self>, target: &str) -> Result<()> {
        if self.options.safe_mode || self.closing.get() {
            return Err(denied());
        }
        let mut child = command(&self.options.python_worker);
        // Native components start QApplication. Managed workers stay headless.
        for key in [
            "QT_QPA_PLATFORM",
            "DISPLAY",
            "XAUTHORITY",
            "WAYLAND_DISPLAY",
        ] {
            if let Some(value) = std::env::var_os(key) {
                child.env(key, value);
            }
        }
        let token = credential()?;
        child
            .args(&self.options.python_args)
            .arg("--native-component")
            .arg(target)
            .env("BANDORI_PLUGIN_COMPONENT_TOKEN", &token)
            .env("BANDORI_PET_PLUGIN_HOME", &self.options.home);
        self.spawn(&format!("native:{target}"), child, token, Value::Null)
    }

    fn spawn(
        self: &Rc<Self>,
        id: &str,
        mut cmd: Command,
        token: String,
        grants: Value,
    ) -> Result<()> {
        let mut workers = self.workers.borrow_mut();
        if workers.entries.len() >= 96 {
            return Err(Error::Busy);
        }
        if !workers.lifecycle.start(id) {
            return Err(Error::Busy);
        }
        let child = match launch(cmd.env("BANDORI_PLUGIN_RPC_NAME", self.endpoint())) {
            Ok(child) => child,
            Err(e) => {
                workers.lifecycle.finish(id);
                return Err(e);
            }
        };
        let pid = child.child.id().unwrap_or_default();
        let (state, rx) = watch::channel(Control::Starting);
        let (done, finished) = watch::channel(false);
        workers.entries.insert(
            id.into(),
            Worker {
                pid,
                token,
                peer: None,
                state,
                done: finished,
                grants,
                reported: None,
            },
        );
        let host = self.clone();
        let id = id.to_owned();
        spawn_local(async move {
            let fault = supervise(child, rx).await;
            let reported = host
                .workers
                .borrow()
                .entries
                .get(&id)
                .and_then(|w| w.reported);
            let expected = host.cleanup_worker(&id);
            if !expected
                && !host.closing.get()
                && reported.is_none_or(|t| t.elapsed() > Duration::from_secs(2))
            {
                if let Some(reason) = fault {
                    if let Err(e) = host.record_fault(&id, reason, reported.is_none()).await {
                        tracing::error!(code = e.code(), "Plugin fault could not be recorded");
                    }
                }
            }
            let _ = done.send(true);
        });
        Ok(())
    }

    pub fn ready(self: &Rc<Self>, id: &str) {
        let mut workers = self.workers.borrow_mut();
        if !workers.lifecycle.ready(id) {
            return;
        }
        if let Some(worker) = workers.entries.get(id) {
            let _ = worker.state.send(Control::Ready);
        }
        drop(workers);
        self.contributions_changed();
        let started = self.routes.borrow().started.clone();
        if let Some(payload) = started {
            self.notify("app.started", &payload, Some(id));
        }
    }

    pub fn disconnect_worker(&self, id: &str, key: u64) {
        if let Some(w) = self.workers.borrow().entries.get(id) {
            if w.peer == Some(key)
                && matches!(*w.state.borrow(), Control::Starting | Control::Ready)
            {
                let _ = w.state.send(Control::Kill);
            }
        }
    }

    fn cleanup_worker(self: &Rc<Self>, id: &str) -> bool {
        let mut workers = self.workers.borrow_mut();
        let expected = workers.lifecycle.finish(id);
        let worker = workers.entries.remove(id);
        drop(workers);
        if let Some(key) = worker.and_then(|w| w.peer) {
            self.sessions.borrow_mut().disconnect(key);
            if let Some(peer) = self.peers.borrow().get(&key) {
                peer.close();
            }
            let changed = self.routes.borrow_mut().remove_peer(key);
            if changed {
                self.contributions_changed();
            }
        }
        self.temporary.borrow_mut().remove_plugin(id);
        expected
    }

    fn retire(&self, id: &str, reason: &str) -> Option<watch::Receiver<bool>> {
        let mut workers = self.workers.borrow_mut();
        let initial = workers.lifecycle.stop(id);
        let worker = workers.entries.get_mut(id)?;
        if initial {
            worker.token.clear();
            if let Some(key) = worker.peer {
                self.sessions.borrow_mut().retire(key);
                if let Some(peer) = self.peers.borrow().get(&key) {
                    let _ = peer.notify("plugin.shutdown", json!({"reason":reason}));
                }
            }
            let _ = worker.state.send(Control::Grace);
        }
        Some(worker.done.clone())
    }

    pub async fn stop_worker(&self, id: &str, reason: &str) -> Result<()> {
        if let Some(mut done) = self.retire(id, reason) {
            timeout(Duration::from_secs(3), done.wait_for(|d| *d))
                .await
                .map_err(|_| Error::Timeout)?
                .map_err(|_| Error::Disconnected)?;
        }
        Ok(())
    }
    pub async fn shutdown_workers(self: &Rc<Self>) {
        let ids = self
            .workers
            .borrow()
            .entries
            .keys()
            .cloned()
            .collect::<Vec<_>>();
        let pending = ids
            .iter()
            .filter_map(|id| self.retire(id, "application_shutdown"))
            .collect::<Vec<_>>();
        // All shutdown requests have already been queued, so slow guests share one deadline.
        if timeout(Duration::from_secs(2), async {
            for mut done in pending {
                let _ = done.wait_for(|d| *d).await;
            }
        })
        .await
        .is_err()
        {
            tracing::warn!("Plugin shutdown exceeded the grace period");
        }
    }

    pub async fn worker_report(self: &Rc<Self>, id: &str, key: u64) -> Result<()> {
        let first = {
            let mut workers = self.workers.borrow_mut();
            let w = workers
                .entries
                .get_mut(id)
                .filter(|w| w.peer == Some(key))
                .ok_or_else(denied)?;
            if w.reported
                .is_some_and(|t| t.elapsed() <= Duration::from_secs(2))
            {
                return Ok(());
            }
            w.reported.replace(Instant::now()).is_none()
        };
        self.record_fault(id, "Plugin reported an execution failure", first)
            .await
    }

    pub async fn record_fault(
        self: &Rc<Self>,
        id: &str,
        message: &'static str,
        first: bool,
    ) -> Result<()> {
        if !valid_plugin_id(id) {
            return Ok(());
        }
        let path = self.options.home.join("plugins.json");
        let owner = id.to_owned();
        let disabled = spawn_blocking(move || -> Result<bool> {
            let _lock = lock_state(&path)?;
            let mut state = load_state(&path)?;
            let Some(item) = state["plugins"].get_mut(&owner).filter(|v| v.is_object()) else {
                return Ok(false);
            };
            let old = item["faults"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_f64)
                .collect();
            let now = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs_f64();
            let (faults, disabled) = record_worker_fault(old, now, first);
            item["faults"] = json!(faults);
            item["last_fault"] = json!(message);
            if disabled {
                item["enabled"] = json!(false);
                item["disabled_reason"] = json!("circuit_breaker");
            }
            save_state(&path, state)?;
            Ok(disabled)
        })
        .await
        .map_err(failed_job)??;
        self.inform("plugin.fault", json!({"plugin_id":id}));
        if disabled {
            self.stop_worker(id, "circuit_breaker").await?;
        }
        Ok(())
    }

    pub async fn log(&self, id: &str, data: &Value) -> Result<()> {
        if !valid_plugin_id(id) {
            return Err(denied());
        }
        let folder = self.options.home.join("logs");
        let file = folder.join(format!("{id}.log"));
        let level = match data["level"].as_str() {
            Some("warning") => "WARN",
            Some("error") => "ERROR",
            Some("debug") => "DEBUG",
            _ => "INFO",
        };
        let mut message = data["message"]
            .as_str()
            .unwrap_or_default()
            .chars()
            .take(65_536)
            .collect::<String>();
        if pet_plugin_core::is_sensitive_key(&message)
            || message.to_ascii_lowercase().contains("bearer ")
        {
            message = "[redacted]".into();
        }
        let line = format!("[{level}] {}\n", message.replace(['\r', '\n'], " "));
        spawn_blocking(move || -> Result<()> {
            fs::create_dir_all(folder)?;
            if let Ok(meta) = fs::symlink_metadata(&file) {
                if !meta.is_file() || meta.is_symlink() {
                    return Err(denied());
                }
                if meta.len() > 2 << 20 {
                    fs::rename(&file, file.with_extension("log.1"))?;
                }
            }
            fs::OpenOptions::new()
                .append(true)
                .create(true)
                .open(file)?
                .write_all(line.as_bytes())?;
            Ok(())
        })
        .await
        .map_err(failed_job)?
    }
}

async fn supervise(
    mut tree: ChildTree,
    mut control: watch::Receiver<Control>,
) -> Option<&'static str> {
    let child = &mut tree.child;
    let deadline = Instant::now() + STARTUP;
    let reason = loop {
        let signal = *control.borrow_and_update();
        match signal {
            Control::Grace => {
                if matches!(timeout(GRACE, child.wait()).await, Ok(Ok(_))) {
                    return None;
                }
                break None;
            }
            Control::Kill => break Some("Worker RPC disconnected or timed out"),
            _ => (),
        }
        tokio::select! {
            status = child.wait() => return match status {
                Ok(status) if status.success() => None,
                _ => Some("Worker exited abnormally"),
            },
            changed = control.changed() => if changed.is_err() {break None;},
            () = sleep_until(deadline), if signal==Control::Starting => break Some("Worker activation timed out"),
        }
    };
    // A venv launcher may be a different process from the interpreter.
    // Wait for both before reporting a forced stop to the plugin manager.
    #[cfg(windows)]
    {
        let members = tree.job.members().unwrap_or_else(|err| {
            tracing::warn!(kind=?err.kind(), "Could not enumerate plugin job");
            Vec::new()
        });
        if tree.job.terminate().is_ok() {
            let _ = child.wait().await;
            let drain = async {
                while !members.iter().all(pet_process::windows::exited) {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
            };
            if timeout(Duration::from_millis(500), drain).await.is_err() {
                tracing::warn!("Plugin descendants exceeded the shutdown deadline");
            }
            return reason;
        }
    }
    if let Err(e) = child.kill().await {
        tracing::debug!(kind=?e.kind(),"Plugin worker exited during termination");
        let _ = child.wait().await;
    }
    reason
}
