//! Native plugin supervisor, with neither an embedded interpreter nor a GUI dependency.
//! Only a trusted component receives the component environment. Managed workers
//! instead receive a single-generation credential scoped to their own identity.
mod admin;
mod capabilities;
mod chat;
mod error;
mod network;
mod policy;
mod process;
mod routes;
mod supervisor;
mod transport;

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
pub use error::{Error, Result};
pub use policy::check_operation;
use serde_json::{json, Value};
use std::{
    env,
    path::PathBuf,
    sync::{mpsc as sync, Arc},
    thread,
    time::{Duration, Instant},
};
use tokio::{
    runtime::Builder,
    sync::{mpsc, oneshot},
    task::LocalSet,
};

/// Explicit executable locations keep development and frozen builds separate.
#[derive(Clone, Debug)]
pub struct PluginOptions {
    pub home: PathBuf,
    pub app_version: String,
    pub safe_mode: bool,
    pub wasm_worker: PathBuf,
    pub lua_worker: PathBuf,
    pub python_worker: PathBuf,
    /// Source builds pass the absolute script path. A frozen worker needs no prefix.
    pub python_args: Vec<String>,
}

/// Mirrors platformdirs.user_data_path("BandoriPet", "BandoriPet") / "plugins".
pub fn default_home() -> Result<PathBuf> {
    if let Some(value) = env::var_os("BANDORI_PET_PLUGIN_HOME").filter(|s| !s.is_empty()) {
        let path = PathBuf::from(value);
        if let Ok(tail) = path.strip_prefix("~") {
            return env::home_dir()
                .map(|home| home.join(tail))
                .ok_or(Error::Internal("No user home directory"));
        }
        return Ok(path);
    }
    #[cfg(windows)]
    let base = env::var_os("LOCALAPPDATA").map(|p| PathBuf::from(p).join("BandoriPet"));
    #[cfg(target_os = "macos")]
    let base = env::home_dir().map(|p| p.join("Library/Application Support"));
    #[cfg(all(unix, not(target_os = "macos")))]
    let base = env::var_os("XDG_DATA_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| env::home_dir().map(|p| p.join(".local/share")));
    Ok(base
        .ok_or(Error::Internal("No application data directory"))?
        .join("BandoriPet/plugins"))
}

fn credential() -> Result<String> {
    let mut random = [0; 32];
    getrandom::fill(&mut random).map_err(|_| Error::Internal("No system randomness"))?;
    Ok(URL_SAFE_NO_PAD.encode(random))
}

type Service = Arc<dyn Fn(&str, Value) -> std::result::Result<Value, String> + Send + Sync>;

enum Reply {
    Blocking(sync::SyncSender<Result<Value>>),
    Async(oneshot::Sender<Result<Value>>),
}

impl Reply {
    fn send(self, result: Result<Value>) {
        match self {
            Self::Blocking(tx) => {
                let _ = tx.send(result);
            }
            Self::Async(tx) => {
                let _ = tx.send(result);
            }
        }
    }
}

struct Command {
    method: String,
    params: Value,
    reply: Option<Reply>,
    deadline: Instant,
}

#[derive(Clone)]
pub struct PluginClient {
    sender: mpsc::Sender<Command>,
}

impl PluginClient {
    fn send(&self, command: Command) -> Result<()> {
        self.sender.try_send(command).map_err(|err| match err {
            mpsc::error::TrySendError::Closed(_) => Error::Disconnected,
            mpsc::error::TrySendError::Full(_) => Error::Busy,
        })
    }

    /// Queue an event without waiting on a plugin or a service.
    pub fn notify(&self, event: &str, payload: Value) -> Result<()> {
        self.send(Command {
            method: "component.event.notify".into(),
            params: json!({"event":event,"payload":payload}),
            reply: None,
            deadline: Instant::now() + Duration::from_secs(10),
        })
    }

    /// Synchronous adapter for non-UI runtime work. The public RPC method names
    /// match the component bridge and carry no worker credential.
    pub fn request(&self, method: &str, params: Value, timeout: Duration) -> Result<Value> {
        let deadline = Instant::now().checked_add(timeout).ok_or(Error::Timeout)?;
        let (tx, rx) = sync::sync_channel(1);
        self.send(Command {
            method: method.into(),
            params,
            reply: Some(Reply::Blocking(tx)),
            deadline,
        })?;
        rx.recv_timeout(timeout).map_err(|e| match e {
            sync::RecvTimeoutError::Disconnected => Error::Disconnected,
            sync::RecvTimeoutError::Timeout => Error::Timeout,
        })?
    }
    pub async fn request_async(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
    ) -> Result<Value> {
        let deadline = Instant::now().checked_add(timeout).ok_or(Error::Timeout)?;
        let (tx, rx) = oneshot::channel();
        self.send(Command {
            method: method.into(),
            params,
            reply: Some(Reply::Async(tx)),
            deadline,
        })?;
        tokio::time::timeout(timeout, rx)
            .await
            .map_err(|_| Error::Timeout)?
            .map_err(|_| Error::Disconnected)?
    }
}

pub struct PluginHost {
    endpoint: String,
    token: String,
    client: PluginClient,
    stop: Option<oneshot::Sender<()>>,
    thread: Option<thread::JoinHandle<()>>,
}

impl PluginHost {
    /// Starts a local listener and its supervisor. The service bridge is invoked
    /// on bounded blocking workers, never on the socket or GUI thread.
    pub fn start(
        options: PluginOptions,
        service: impl Fn(&str, Value) -> std::result::Result<Value, String> + Send + Sync + 'static,
    ) -> Result<Self> {
        let (sender, rx) = mpsc::channel(128);
        let (started, ready) = sync::sync_channel(1);
        let (stop, stopped) = oneshot::channel();
        let token = credential()?;
        let secret = token.clone();
        let runtime = Builder::new_current_thread()
            .enable_all()
            .max_blocking_threads(6)
            .thread_keep_alive(Duration::from_secs(4))
            .thread_name("plugin-io")
            .build()?;
        let thread = thread::Builder::new()
            .name("plugin-supervisor".into())
            .spawn(move || {
                let local = LocalSet::new();
                local.block_on(&runtime, async move {
                    let server =
                        match supervisor::Supervisor::new(options, secret, Arc::new(service)) {
                            Ok(server) => server,
                            Err(e) => {
                                let _ = started.send(Err(e));
                                return;
                            }
                        };
                    if started.send(Ok(server.endpoint().to_owned())).is_ok() {
                        server.run(rx, stopped).await;
                    }
                });
                drop(local);
                runtime.shutdown_timeout(Duration::from_millis(250));
            })?;
        let endpoint = ready
            .recv_timeout(Duration::from_secs(5))
            .map_err(|e| match e {
                sync::RecvTimeoutError::Timeout => Error::Timeout,
                sync::RecvTimeoutError::Disconnected => Error::Disconnected,
            })??;
        Ok(Self {
            endpoint,
            token,
            client: PluginClient { sender },
            stop: Some(stop),
            thread: Some(thread),
        })
    }
    pub fn client(&self) -> PluginClient {
        self.client.clone()
    }
    pub fn component_env(&self) -> [(&'static str, &str); 2] {
        [
            ("BANDORI_PLUGIN_RPC_NAME", &self.endpoint),
            ("BANDORI_PLUGIN_COMPONENT_TOKEN", &self.token),
        ]
    }
    pub fn shutdown(&mut self) {
        if let Some(tx) = self.stop.take() {
            let _ = tx.send(());
        }
        if self.thread.take().is_some_and(|t| t.join().is_err()) {
            tracing::error!("Plugin supervisor thread stopped abnormally");
        }
    }
}

impl Drop for PluginHost {
    fn drop(&mut self) {
        self.shutdown();
    }
}
