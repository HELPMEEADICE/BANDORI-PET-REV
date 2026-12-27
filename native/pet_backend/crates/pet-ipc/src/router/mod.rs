//! Session owner. One native thread drives both ingress rings. Neither its
//! forward progress nor its lifetime depends on an interpreter or UI callback.
mod routes;

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::message::{encode_into, is_reliable, split};
use crate::wake::Wake;
use crate::{Error, Queue, Result};

const TTL: Duration = Duration::from_secs(8);
const MAX_PEERS: usize = 512;
const MAILBOX_SIZE: usize = 512;
const MAX_FIELD: usize = 1024;
pub const DEFAULT_SLOTS: [u32; 4] = if cfg!(target_os = "macos") {
    [8, 32, 8, 8] // Preserve the existing combined macOS mapping budget.
} else {
    [64, 128, 64, 128]
};
pub const SLOT_BYTES: u32 = 65536;
pub type Event = (String, String);

#[derive(Default)]
struct Peer {
    kind: String,
    character: String,
    seen: Option<Instant>,
    position: Option<String>,
    ready: bool,
    ended_drag: Option<String>,
    interaction: Option<Vec<serde_json::Value>>,
    announced: bool,
}

#[derive(Default, Clone, Debug)]
pub struct Stats {
    pub received: u64,
    pub forwarded: u64,
    pub coalesced: u64,
    pub dropped_reliable: u64,
    pub dropped_transient: u64,
    pub rejected: u64,
    pub events: u64,
    pub event_overflow: u64,
    pub publish_errors: u64,
    pub read_errors: u64,
    pub shutdown_replies: u64,
}

struct Session {
    // Destroy wake endpoints before dropping the queue owner locks.
    wake: Arc<[Wake; 2]>,
    inputs: [Queue; 2],
    outputs: [Queue; 2],
    id: String,
    encoded: Vec<u8>,
    peers: HashMap<String, Peer>,
    owned: HashMap<String, (String, String)>,
    retired: HashMap<String, Instant>,
    mouths: HashMap<String, (String, Instant)>,
    settings: Option<String>,
    status: Option<String>,
    stopping: bool,
    subscriptions: HashSet<String>,
    pending: VecDeque<Event>,
    notified: bool,
    generation: u64,
    next_cleanup: Instant,
    stats: Stats,
}

impl Session {
    fn publish(&mut self, line: &str, exclude: &str) -> bool {
        let reliable = is_reliable(line);
        if encode_into(&mut self.encoded, &self.id, line, exclude, "", reliable).is_err() {
            self.stats.publish_errors += 1;
            return false;
        }
        let raw = std::str::from_utf8(&self.encoded).unwrap_or_default();
        match self.outputs[reliable as usize].publish(raw) {
            Ok(()) => {
                self.stats.forwarded += 1;
                true
            }
            Err(error) => {
                self.stats.publish_errors += 1;
                eprintln!("pet-ipc: outbound publish failed: {error}");
                false
            }
        }
    }

    fn event(&mut self, sender: &str, line: &str) {
        let (topic, _) = split(line);
        if self.subscriptions.contains(topic) {
            self.enqueue(sender, line);
        }
    }

    fn enqueue(&mut self, sender: &str, line: &str) {
        let topic = split(line).0;
        let latest = matches!(topic, "PEER_POS" | "LIP" | "PEER_DRAG");
        if latest {
            if let Some(i) = self.pending.iter().position(|(id, old)| {
                id == sender
                    && split(old).0 == topic
                    && (topic != "LIP" || split(split(old).1).0 == split(split(line).1).0)
            }) {
                self.pending.remove(i);
                self.stats.coalesced += 1;
            }
        }
        if self.pending.len() == MAILBOX_SIZE {
            self.stats.event_overflow += 1;
            // Drop a transient first. A stalled UI never blocks native delivery.
            let victim = self.pending.iter().position(|(_, old)| !is_reliable(old));
            if let Some(i) = victim {
                self.pending.remove(i);
            } else if !is_reliable(line) {
                return;
            } else {
                eprintln!("pet-ipc: business event mailbox overflow");
                self.pending.pop_front();
            }
        }
        self.stats.events += 1;
        self.pending.push_back((sender.to_owned(), line.to_owned()));
    }

    fn pump(&mut self) {
        let now = Instant::now();
        for index in [1, 0] {
            let queue = &mut self.inputs[index];
            let previous = queue.dropped_messages();
            let batch = match queue.read() {
                Ok(lines) => lines,
                Err(error) => {
                    self.stats.read_errors += 1;
                    eprintln!("pet-ipc: ingress {index} failed: {error}");
                    continue;
                }
            };
            let dropped = queue.dropped_messages() - previous;
            if dropped != 0 {
                if index == 1 {
                    self.stats.dropped_reliable += dropped;
                } else {
                    self.stats.dropped_transient += dropped;
                }
                eprintln!("pet-ipc: ingress {index} lost {dropped} messages");
            }
            self.stats.received += batch.len() as u64;
            self.route_batch(batch, now, index == 0);
        }
        if now >= self.next_cleanup {
            self.expire(now);
            self.next_cleanup = now + Duration::from_millis(500);
        }
        self.generation = self.generation.wrapping_add(1);
    }
}

#[derive(Default)]
struct Shared {
    session: Mutex<Option<Session>>,
    changed: Condvar,
    synced: Condvar,
}

impl Shared {
    fn lock(&self) -> MutexGuard<'_, Option<Session>> {
        self.session.lock().unwrap_or_else(|e| e.into_inner())
    }
}

pub struct Router {
    shared: Arc<Shared>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

fn create(path: &Path, count: u32) -> Result<Queue> {
    let mut n = count;
    loop {
        match Queue::create(path, n, SLOT_BYTES) {
            Err(Error::Io(_)) if n > 2 => n /= 2,
            other => return other,
        }
    }
}

impl Router {
    /// Paths are main-in, main-reliable-in, main-out, main-control.
    pub fn start(
        paths: [PathBuf; 4],
        id: String,
        topics: Vec<String>,
        slots: [u32; 4],
    ) -> Result<Self> {
        let inputs = [create(&paths[0], slots[0])?, create(&paths[1], slots[1])?];
        let wake = Arc::new([Wake::listen(&paths[0])?, Wake::listen(&paths[1])?]);
        let waiter = Arc::clone(&wake);
        let outputs = [create(&paths[2], slots[2])?, create(&paths[3], slots[3])?];
        let shared = Arc::new(Shared::default());
        *shared.lock() = Some(Session {
            wake,
            inputs,
            outputs,
            id,
            encoded: Vec::with_capacity(512),
            subscriptions: topics.into_iter().collect(),
            pending: VecDeque::new(),
            peers: HashMap::new(),
            owned: HashMap::new(),
            mouths: HashMap::new(),
            retired: HashMap::new(),
            settings: None,
            status: None,
            stopping: false,
            notified: false,
            generation: 0,
            next_cleanup: Instant::now(),
            stats: Stats::default(),
        });
        let state = Arc::clone(&shared);
        let worker = thread::Builder::new()
            .name("pet-ipc-router".into())
            .spawn(move || {
                loop {
                    {
                        let mut guard = state.lock();
                        let Some(session) = guard.as_mut() else { break };
                        let before = session.pending.is_empty();
                        session.pump();
                        if before && !session.pending.is_empty() {
                            state.changed.notify_one();
                        }
                        state.synced.notify_all();
                    }
                    // Compatibility sweep for pre-notifier binaries and killed writers.
                    Wake::wait(&waiter, 250);
                }
            })?;
        Ok(Self {
            shared,
            worker: Mutex::new(Some(worker)),
        })
    }

    fn with<T>(&self, f: impl FnOnce(&mut Session) -> T) -> Result<T> {
        let mut state = self.shared.lock();
        let session = state.as_mut().ok_or(Error::Detached)?;
        let empty = session.pending.is_empty();
        let result = f(session);
        if empty && !session.pending.is_empty() {
            self.shared.changed.notify_one();
        }
        Ok(result)
    }

    /// Owner commands never loop back into the inbound queues. Only committed
    /// settings/status may be cached, not requests, plugin messages or receipts.
    pub fn publish(&self, line: &str, exclude: &str, replay: bool) -> Result<bool> {
        let line = line.trim_end_matches(['\r', '\n']);
        self.with(|s| {
            if line == "SHUTDOWN" {
                s.stopping = true;
            }
            if replay && line.len() <= SLOT_BYTES as usize {
                match split(line).0 {
                    "SETTINGS" => s.settings = Some(line.to_owned()),
                    "SCREEN_STATUS" => s.status = Some(line.to_owned()),
                    _ => {}
                }
            }
            s.publish(line, exclude)
        })
    }

    pub fn subscribe(&self, topics: Vec<String>) -> Result<()> {
        self.with(|s| s.subscriptions = topics.into_iter().collect())
    }

    /// One outstanding notification at a time, even when the UI is paused.
    pub fn wait_ready(&self) -> bool {
        let mut state = self.shared.lock();
        while let Some(s) = state.as_mut() {
            if !s.pending.is_empty() && !s.notified {
                s.notified = true;
                return true;
            }
            state = self
                .shared
                .changed
                .wait(state)
                .unwrap_or_else(|e| e.into_inner());
        }
        false
    }

    /// Wait for an ingress snapshot *after* a settings child has exited.
    /// A waiter never reads or routes the rings.
    pub fn sync(&self) -> Result<()> {
        let mut state = self.shared.lock();
        let session = state.as_ref().ok_or(Error::Detached)?;
        let generation = session.generation;
        session.wake[0].signal();
        while state.as_ref().is_some_and(|s| s.generation == generation) {
            state = self
                .shared
                .synced
                .wait(state)
                .unwrap_or_else(|e| e.into_inner());
        }
        state.as_ref().map(|_| ()).ok_or(Error::Detached)
    }

    pub fn drain(&self) -> Result<Vec<Event>> {
        self.with(|s| {
            s.notified = false;
            s.pending.drain(..).collect()
        })
    }

    pub fn stats(&self) -> Result<Stats> {
        self.with(|s| s.stats.clone())
    }

    pub fn position(&self, id: &str) -> Result<Option<String>> {
        self.with(|s| s.peers.get(id).and_then(|p| p.position.clone()))
    }

    pub fn has_pet(&self) -> Result<bool> {
        self.with(|s| s.peers.values().any(|p| p.kind == "PET"))
    }

    pub fn chat_busy(&self) -> Result<bool> {
        self.with(|s| {
            s.peers
                .values()
                .any(|p| p.kind == "CHAT" && p.interaction.as_ref().is_none_or(|v| v[0] == true))
        })
    }

    pub fn peers(&self) -> Result<Vec<(String, String, String, bool)>> {
        self.with(|s| {
            s.peers
                .iter()
                .map(|(id, p)| (id.clone(), p.kind.clone(), p.character.clone(), p.announced))
                .collect()
        })
    }

    pub fn own_pet(&self, id: String, character: String, costume: String) -> Result<()> {
        self.with(|s| {
            s.retired.remove(&id);
            s.owned.insert(id, (character, costume));
        })
    }

    pub fn retire_pet(&self, id: &str, replacing: bool) -> Result<()> {
        self.with(|s| {
            if s.owned.remove(id).is_some() {
                s.retired.insert(id.to_owned(), Instant::now());
                s.remove(id, !replacing);
            }
        })
    }

    pub fn close(&self) {
        let mut worker = self.worker.lock().unwrap_or_else(|e| e.into_inner());
        let Some(worker) = worker.take() else { return };
        let session = self.shared.lock().take();
        if let Some(s) = &session {
            s.wake[0].signal();
        }
        self.shared.changed.notify_all();
        self.shared.synced.notify_all();
        if worker.join().is_err() {
            eprintln!("pet-ipc: worker panicked");
        }
        drop(session);
    }
}

impl Drop for Router {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used)]
mod tests;
