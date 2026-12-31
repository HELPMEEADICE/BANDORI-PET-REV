//! Isolated, bounded, cancellable background services for the native host.
//!
//! Only the host persists configuration and owns windows and child processes.
//! The callback passed to [Services::start] must be nonblocking. A successful
//! return means enqueued, never that the user saw a message.

mod attachments;
mod care;
mod companion;
mod context;
mod desktop;
mod events;
mod external;
mod http;
mod napcat;
mod onebot;
mod outfit;
mod schedule;
mod screen;
#[cfg(test)]
mod test_support;
mod usage;
mod voice;

use context::Context;
use serde_json::{json, Value};
use std::{
    io,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, OnceLock,
    },
    thread::{self, JoinHandle},
    time::Duration,
};
use tokio::{
    runtime::Builder,
    sync::{mpsc, oneshot, watch},
    task::JoinSet,
};

/// Private in-process messages. Never log the payload or serialize this enum
/// wholesale: configuration updates and chat calls may contain credentials.
pub enum Event {
    Broadcast(String),
    Notify {
        title: String,
        text: String,
        reply: oneshot::Sender<bool>,
    },
    Patch {
        expected: Value,
        changes: Value,
        reply: oneshot::Sender<bool>,
    },
    Chat {
        source: String,
        method: String,
        params: Value,
        reply: oneshot::Sender<Result<Value, String>>,
    },
    PresentScreen {
        context: Value,
        text: String,
        reply: oneshot::Sender<String>,
    },
    ScreenStatus(Value),
}

/// Owner of the service thread. Dropping the owner revokes future callbacks,
/// stops listeners and waits for the thread even when startup was unsuccessful.
pub struct Services {
    settings: watch::Sender<Arc<Value>>,
    facts: watch::Sender<Arc<Value>>,
    audio: mpsc::Sender<Value>,
    manual: mpsc::Sender<String>,
    resumed: watch::Sender<u64>,
    screen_generation: Arc<AtomicU64>,
    outfit_generation: Arc<AtomicU64>,
    outfits: mpsc::Sender<outfit::Input>,
    lip_queue: Arc<OnceLock<PathBuf>>,
    stopping: Arc<AtomicBool>,
    quit: Option<oneshot::Sender<()>>,
    task: Option<JoinHandle<()>>,
}

impl Services {
    pub fn start(
        data_dir: PathBuf,
        assets: PathBuf,
        cfg: Value,
        send: impl Fn(Event) -> bool + Send + Sync + 'static,
    ) -> io::Result<Self> {
        let runtime = Builder::new_current_thread()
            .thread_name("bandori-background")
            .max_blocking_threads(4)
            .enable_all()
            .build()?;
        let (settings, cfg) = watch::channel(Arc::new(cfg));
        let (facts, desktop) = watch::channel(Arc::new(json!({})));
        let (audio, frames) = mpsc::channel(72);
        let (outfits, captures) = mpsc::channel(32);
        let (manual, tests) = mpsc::channel(1);
        let (resumed, resume) = watch::channel(0);
        let (quit, exit) = oneshot::channel();
        let stopping = Arc::new(AtomicBool::new(false));
        let context = Context::new(data_dir, assets, cfg, desktop, send, stopping.clone());
        let lip_queue = context.lip_queue.clone();
        let screen_generation = context.screen_generation.clone();
        let outfit_generation = context.outfit_generation.clone();
        let task = thread::Builder::new()
            .name("bandori-services".into())
            .spawn(move || {
                runtime.block_on(run(context, exit, frames, tests, resume, captures));
                // Drop cancelled DNS lookups that outlive shutdown. Any outstanding
                // database work also sees the stop flag and cannot re-open a store.
                runtime.shutdown_timeout(Duration::from_secs(1));
            })?;
        Ok(Self {
            settings,
            facts,
            audio,
            manual,
            resumed,
            screen_generation,
            outfit_generation,
            outfits,
            stopping,
            lip_queue,
            quit: Some(quit),
            task: Some(task),
        })
    }

    pub fn reload(&self, cfg: Value) {
        self.settings.send_if_modified(|old| {
            if old.as_ref() == &cfg {
                return false;
            }
            // A disable followed immediately by a re-enable may be coalesced
            // by watch. An in-flight capture must still lose its authority.
            if !screen::same_route(old, &cfg) {
                self.screen_generation.fetch_add(1, Ordering::AcqRel);
            }
            if !outfit::same_route(old, &cfg) {
                self.outfit_generation.fetch_add(1, Ordering::AcqRel);
            }
            *old = Arc::new(cfg);
            true
        });
    }

    /// Keep the latest low-frequency semantic state only. The position and
    /// lip-sync data paths stay in pet-ipc and bypass the service queue.
    pub fn state(&self, facts: Value) {
        self.facts.send_replace(Arc::new(facts));
    }

    /// Bind this generation's transient main-in queue exactly once.
    pub fn set_lip_queue(&self, path: PathBuf) -> bool {
        self.lip_queue.set(path).is_ok()
    }

    pub fn screen_test(&self, operation: String) -> bool {
        self.manual.try_send(operation).is_ok()
    }

    pub fn screen_resumed(&self) {
        self.screen_generation.fetch_add(1, Ordering::AcqRel);
        self.resumed
            .send_modify(|generation| *generation = generation.wrapping_add(1));
    }

    pub fn chat_audio(&self, msg: Value) -> bool {
        msg["kind"] == "audio"
            && msg["bytes"].as_str().is_none_or(|v| v.len() <= 349_528)
            && self.audio.try_send(msg).is_ok()
    }

    /// Accept completion only from the renderer bound to the current role.
    /// Paths are compared to a generated pending path, never opened verbatim.
    pub fn outfit_snapshot(&self, character: &str, instance: &str, path: &str) -> bool {
        if path.is_empty() || path.len() > 131072 || instance.is_empty() || character.is_empty() {
            return false;
        }
        self.outfits
            .try_send(outfit::Input::Snapshot {
                character: character.into(),
                instance: instance.into(),
                path: path.into(),
            })
            .is_ok()
    }

    /// Compatibility for authenticated pre-migration pet peers.
    pub fn outfit_description(&self, instance: &str, entry: Value) -> bool {
        !instance.is_empty()
            && entry.is_object()
            && self
                .outfits
                .try_send(outfit::Input::Description {
                    instance: instance.into(),
                    entry,
                })
                .is_ok()
    }

    pub fn shutdown(&mut self) {
        self.stopping.store(true, Ordering::Release);
        if let Some(quit) = self.quit.take() {
            let _ = quit.send(());
        }
        if let Some(task) = self.task.take() {
            if task.join().is_err() {
                tracing::error!("service supervisor failed");
            }
        }
    }
}

impl Drop for Services {
    fn drop(&mut self) {
        self.shutdown()
    }
}

async fn run(
    ctx: Context,
    mut exit: oneshot::Receiver<()>,
    frames: mpsc::Receiver<Value>,
    tests: mpsc::Receiver<String>,
    resume: watch::Receiver<u64>,
    captures: mpsc::Receiver<outfit::Input>,
) {
    let mut tasks = JoinSet::new();
    let (silence, silent) = oneshot::channel();
    let voice = tokio::spawn(voice::run(ctx.clone(), silent));
    let (stop_companion, closing) = oneshot::channel();
    let companion = tokio::spawn(companion::supervise(ctx.clone(), frames, closing));
    let (end_session, end) = oneshot::channel();
    let usage = tokio::spawn(usage::supervise(ctx.clone(), end));
    tasks.spawn(napcat::supervise(ctx.clone()));
    tasks.spawn(http::supervise(ctx.clone(), http::Endpoint::Ai));
    tasks.spawn(http::supervise(ctx.clone(), http::Endpoint::Chat));
    tasks.spawn(events::run(ctx.clone(), resume.clone()));
    tasks.spawn(attachments::supervise(ctx.clone()));
    tasks.spawn(outfit::supervise(ctx.clone(), captures));
    tasks.spawn(schedule::supervise(ctx.clone()));
    tasks.spawn(screen::supervise(ctx.clone(), tests, resume));
    loop {
        tokio::select! {
            biased;
            _ = &mut exit => break,
            Some(result) = tasks.join_next(), if !tasks.is_empty() => {
                if result.is_err() { tracing::error!("background service stopped unexpectedly"); }
            }
        }
    }
    ctx.store.interrupt();
    let _ = silence.send(());
    let _ = stop_companion.send(());
    let _ = end_session.send(());
    tasks.shutdown().await;
    if companion.await.is_err() {
        tracing::error!("companion supervisor failed");
    }
    if usage.await.is_err() {
        tracing::error!("usage supervisor failed");
    }
    if voice.await.is_err() {
        tracing::error!("speech worker failed");
    }
}
