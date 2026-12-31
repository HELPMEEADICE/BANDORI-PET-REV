//! Process actors own the OS handles. Ordered stdout precedes the final
//! exit event, so a wizard can commit and launch just before closing.
use crate::runtime::Event;
use anyhow::{ensure, Context, Result};
use pet_process::Lifecycle;
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    sync::{mpsc, oneshot, OwnedSemaphorePermit, Semaphore},
};

pub const MAX_FRAME: usize = 2 * 1024 * 1024 + 1024;
pub type Token = usize;
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Kind {
    Pet(String),
    Chat,
    Compact,
    Radial,
    Settings,
    Music,
}
impl Kind {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Pet(_) => "pet",
            Self::Chat => "chat",
            Self::Compact => "compact",
            Self::Radial => "radial",
            Self::Settings => "settings",
            Self::Music => "music",
        }
    }
}
// A burst of short streaming events should not contend with a single
// multi-MiB configuration reply. Bound the queue by both count and bytes.
struct Frame {
    line: String,
    _bytes: OwnedSemaphorePermit,
}

const PIPE_BUDGET: usize = 2 * MAX_FRAME + 4096;
const PIPE_FRAMES: usize = 256;

pub struct Child {
    pub kind: Kind,
    pub pid: u32,
    pub ready: bool,
    pub started: Instant,
    input: Option<mpsc::Sender<Frame>>,
    budget: std::sync::Arc<Semaphore>,
    stop: Option<oneshot::Sender<Duration>>,
}
impl Child {
    pub fn active(&self) -> bool {
        self.stop.is_some()
    }
    pub fn send(&self, line: String) -> Result<()> {
        ensure!(
            line.len() <= MAX_FRAME && !line.contains(['\r', '\n']),
            "invalid child frame"
        );
        let input = self.input.as_ref().context("child pipe closed")?;
        let bytes = line.len() + 1;
        if line != r#"{"kind":"shutdown"}"# {
            ensure!(
                input.capacity() > 1 && self.budget.available_permits() >= bytes + 64,
                "child pipe busy"
            );
        }
        let permit = self
            .budget
            .clone()
            .try_acquire_many_owned(bytes as u32)
            .map_err(|_| anyhow::anyhow!("child pipe busy"))?;
        input
            .try_send(Frame {
                line,
                _bytes: permit,
            })
            .map_err(|_| anyhow::anyhow!("child pipe busy or disconnected"))
    }
}

pub struct Children {
    pub all: BTreeMap<Token, Child>,
    lifetime: Lifecycle,
    next: Token,
    events: mpsc::Sender<Event>,
}
impl Children {
    pub fn new(events: mpsc::Sender<Event>) -> Self {
        Self {
            all: BTreeMap::new(),
            lifetime: Lifecycle::default(),
            next: 0,
            events,
        }
    }
    pub fn find(&self, kind: &Kind) -> Option<Token> {
        self.all
            .iter()
            .find(|(_, c)| c.active() && &c.kind == kind)
            .map(|(id, _)| *id)
    }
    pub fn status(&self) -> Vec<Value> {
        self.all
            .values()
            .map(
                |c| json!({"kind":c.kind.name(),"pid":c.pid,"ready":c.ready,"retired":!c.active()}),
            )
            .collect()
    }
    pub fn spawn(&mut self, kind: Kind, mut cmd: Command) -> Result<Token> {
        ensure!(self.find(&kind).is_none(), "component already running");
        self.next = self
            .next
            .checked_add(1)
            .context("process token exhausted")?;
        let id = self.next;
        ensure!(self.lifetime.register(id), "runtime stopping");
        let pipe = !matches!(kind, Kind::Pet(_));
        cmd.stdin(if pipe { Stdio::piped() } else { Stdio::null() })
            .stdout(if pipe { Stdio::piped() } else { Stdio::null() })
            .stderr(Stdio::inherit());
        let child = tokio::process::Command::from(cmd)
            .kill_on_drop(true)
            .spawn();
        let mut child = match child {
            Ok(c) => c,
            Err(e) => {
                self.lifetime.begin_reap(id);
                self.lifetime.release(id);
                return Err(e.into());
            }
        };
        let pid = child.id().context("child PID unavailable")?;
        #[cfg(windows)]
        let job = if matches!(
            kind,
            Kind::Settings | Kind::Chat | Kind::Compact | Kind::Radial
        ) {
            // SAFETY: the handle is borrowed from our freshly spawned child.
            let handle = child.raw_handle().context("missing process handle")?;
            // SAFETY: only the trusted settings process may opt an explicitly
            // approved installer out of the otherwise inherited lifetime.
            let assigned = unsafe {
                if kind == Kind::Settings {
                    pet_process::windows::Job::attach_settings(handle)
                } else {
                    pet_process::windows::Job::attach(handle)
                }
            };
            match assigned {
                Ok(job) => Some(job),
                Err(e) => {
                    let _ = child.start_kill();
                    self.lifetime.begin_reap(id);
                    self.lifetime.release(id);
                    return Err(e.into());
                }
            }
        } else {
            None
        };
        let (stop, rx) = oneshot::channel();
        let (input, mut lines) = mpsc::channel::<Frame>(PIPE_FRAMES);
        let events = self.events.clone();
        let reader = child.stdout.take().map(|stdout| {
            let sender = events.clone();
            tokio::spawn(async move {
                let mut reader = BufReader::new(stdout);
                let mut buf = Vec::new();
                loop {
                    buf.clear();
                    match (&mut reader)
                        .take(MAX_FRAME as u64 + 1)
                        .read_until(b'\n', &mut buf)
                        .await
                    {
                        Ok(0) => return,
                        Ok(_) if buf.len() <= MAX_FRAME => {
                            if let Ok(text) = std::str::from_utf8(&buf) {
                                if sender
                                    .send(Event::Line(
                                        id,
                                        text.trim_end_matches(['\r', '\n']).into(),
                                    ))
                                    .await
                                    .is_err()
                                {
                                    return;
                                }
                            }
                        }
                        _ => {
                            let _ = sender.send(Event::PipeError(id)).await;
                            return;
                        }
                    }
                }
            })
        });
        let writer = child.stdin.take().map(|mut stdin| {
            tokio::spawn(async move {
                while let Some(mut frame) = lines.recv().await {
                    frame.line.push('\n');
                    if stdin.write_all(frame.line.as_bytes()).await.is_err() {
                        break;
                    }
                }
            })
        });
        tokio::spawn(async move {
            let mut forced = false;
            let status = tokio::select! {
                result=child.wait()=>result,
                grace=rx=>{
                    match tokio::time::timeout(grace.unwrap_or_default(),child.wait()).await{
                        Ok(result)=>result,
                        Err(_)=>{forced=true;child.kill().await.and_then(|_|child.try_wait()?.ok_or_else(||std::io::Error::other("child not reaped")))}
                    }
                }
            };
            #[cfg(windows)]
            drop(job);
            if let Some(task) = writer {
                task.abort();
                let _ = task.await;
            }
            if let Some(mut task) = reader {
                if tokio::time::timeout(Duration::from_secs(1), &mut task)
                    .await
                    .is_err()
                {
                    task.abort();
                    let _ = task.await;
                    tracing::warn!(pid, "pipe drain timed out");
                }
            }
            if let Err(ref err) = status {
                tracing::error!(pid,%err,"wait failed")
            }
            let _ = events
                .send(Event::Exited(id, status.is_ok_and(|s| s.success()), forced))
                .await;
        });
        tracing::info!(component = kind.name(), pid, "started");
        self.all.insert(
            id,
            Child {
                kind,
                pid,
                ready: false,
                started: Instant::now(),
                input: pipe.then_some(input),
                budget: std::sync::Arc::new(Semaphore::new(PIPE_BUDGET)),
                stop: Some(stop),
            },
        );
        Ok(id)
    }
    pub fn retire(&mut self, id: Token, grace: Duration) {
        if !self.lifetime.retire(id) {
            return;
        }
        if let Some(c) = self.all.get_mut(&id) {
            if matches!(c.kind, Kind::Chat | Kind::Compact) {
                if let Err(error) = c.send(json!({"kind":"shutdown"}).to_string()) {
                    tracing::warn!(%error, pid=c.pid, "shutdown pipe unavailable");
                }
            }
            c.input.take();
            if let Some(stop) = c.stop.take() {
                let _ = stop.send(grace);
            }
        }
    }
    pub fn shutdown(&mut self) {
        if self.lifetime.shutdown() {
            for id in self.all.keys().copied().collect::<Vec<_>>() {
                self.retire(id, Duration::from_millis(1400));
            }
        }
    }
    pub fn reap(&mut self, id: Token, forced: bool) -> Option<Child> {
        if forced {
            self.lifetime.escalate(id);
        }
        if !self.lifetime.begin_reap(id) {
            return None;
        }
        let child = self.all.remove(&id);
        self.lifetime.release(id);
        child
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chat() -> (Child, mpsc::Receiver<Frame>) {
        let (tx, rx) = mpsc::channel(PIPE_FRAMES);
        let (stop, _) = oneshot::channel();
        let child = Child {
            kind: Kind::Chat,
            pid: 123,
            ready: true,
            started: Instant::now(),
            input: Some(tx),
            budget: std::sync::Arc::new(Semaphore::new(PIPE_BUDGET)),
            stop: Some(stop),
        };
        (child, rx)
    }

    #[test]
    fn chat_pipe_enforces_size_count_and_a_reserved_exit_slot() {
        let (child, mut rx) = chat();
        assert!(child.send("a".repeat(MAX_FRAME + 1)).is_err());
        assert!(child.send("bad\nframe".into()).is_err());
        for _ in 0..2 {
            child.send("a".repeat(MAX_FRAME)).unwrap();
        }
        assert!(child.send("b".repeat(4096)).is_err());
        drop(rx.try_recv().unwrap());
        child.send("b".repeat(4096)).unwrap();
        while rx.try_recv().is_ok() {}
        assert_eq!(child.budget.available_permits(), PIPE_BUDGET);
        for _ in 1..PIPE_FRAMES {
            child.send("event".into()).unwrap();
        }
        assert!(child.send("event".into()).is_err());
        child.send(r#"{"kind":"shutdown"}"#.into()).unwrap();
        assert_eq!(rx.len(), PIPE_FRAMES);
        drop(rx);
        assert!(child.send("late".into()).is_err());
        assert_eq!(child.budget.available_permits(), PIPE_BUDGET);
    }
}
