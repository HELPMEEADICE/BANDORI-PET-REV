//! Session owner. One native thread drives both ingress rings. Neither its
//! forward progress nor its lifetime depends on an interpreter or UI callback.
mod output;
mod routes;

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::task::{Poll, Waker};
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
    presentation: Option<String>,
    interaction: Option<Vec<serde_json::Value>>,
    announced: bool,
}

#[derive(Default, Clone, Debug, serde::Serialize)]
pub struct Stats {
    pub received: u64,
    pub forwarded: u64,
    pub coalesced: u64,
    pub dropped_reliable: u64,
    pub dropped_transient: u64,
    pub rejected: u64,
    /// Never log rejected payloads. These disjoint counters account for every
    /// rejection and distinguish late traffic from active protocol errors.
    pub rejected_retired: u64,
    pub rejected_malformed: u64,
    pub rejected_route: u64,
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
    outputs: [output::Lane; 2],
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
    // Bounded separately by the peer table and the single settings child.
    // A busy GUI must not miss its only first-position or exit notification.
    positions_ready: HashSet<String>,
    settings_exited: Option<String>,
    settings_drained: Option<String>,
    notified: bool,
    async_owner: Option<Waker>,
    generation: u64,
    reliable_generation: u64,
    retry_ms: u32,
    next_cleanup: Instant,
    stats: Stats,
}

impl Session {
    fn idle(&self) -> bool {
        self.pending.is_empty()
            && self.positions_ready.is_empty()
            && self.settings_drained.is_none()
    }

    fn send(&mut self, line: &str, exclude: &str, defer: bool) -> Result<()> {
        let lane = is_reliable(line) as usize;
        encode_into(&mut self.encoded, &self.id, line, exclude, "", lane == 1)
            .map_err(std::io::Error::other)?;
        let raw = std::str::from_utf8(&self.encoded).map_err(std::io::Error::other)?;
        self.outputs[lane].send(raw, line, exclude, defer, &mut self.stats)
    }

    fn publish(&mut self, line: &str, exclude: &str) -> bool {
        if let Err(error) = self.send(line, exclude, true) {
            self.stats.publish_errors += 1;
            eprintln!("pet-ipc: outbound publish failed: {error}");
            return false;
        }
        true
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
            let victim = self
                .pending
                .iter()
                .position(|(_, old)| !old.starts_with("CONVERSATION_LEFT\t") && !is_reliable(old));
            if let Some(i) = victim {
                self.pending.remove(i);
            } else if !line.starts_with("CONVERSATION_LEFT\t") && !is_reliable(line) {
                return;
            } else {
                eprintln!("pet-ipc: business event mailbox overflow");
                if let Some((id, _)) = self.pending.pop_front() {
                    // If a state transition was evicted, let the next
                    // presentation heartbeat repair the UI's view.
                    if let Some(peer) = self.peers.get_mut(&id) {
                        peer.presentation = None;
                    }
                }
            }
        }
        self.stats.events += 1;
        self.pending.push_back((sender.to_owned(), line.to_owned()));
    }

    fn pump(&mut self) -> u32 {
        let now = Instant::now();
        let mut retry = false;
        for index in [1, 0] {
            self.outputs[index].flush(&mut self.stats);
            let queue = &mut self.inputs[index];
            let previous = queue.dropped_messages();
            let batch = match queue.read_inner(None, true) {
                Err(Error::InUse) => {
                    retry = true;
                    continue;
                }
                Ok(lines) => lines,
                Err(error) => {
                    self.stats.read_errors += 1;
                    eprintln!("pet-ipc: ingress {index} failed: {error}");
                    continue;
                }
            };
            if index == 1 {
                self.reliable_generation = self.reliable_generation.wrapping_add(1);
            }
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
            if index == 1 && self.settings_exited.is_some() {
                self.settings_drained = self.settings_exited.take();
            }
        }
        if now >= self.next_cleanup {
            self.expire(now);
            self.next_cleanup = now + Duration::from_millis(500);
        }
        if retry || self.outputs.iter().any(output::Lane::pending) {
            // A contended mapping must not hold up another lane or shutdown.
            self.retry_ms = (self.retry_ms * 2).clamp(1, 50);
            return self.retry_ms;
        }
        self.generation = self.generation.wrapping_add(1);
        self.retry_ms = 0;
        250
    }
}

#[derive(Default)]
struct Shared {
    session: Mutex<Option<Session>>,
    changed: Condvar,
    synced: Condvar,
}

impl Shared {
    // Move the waker out while holding the same lock as poll. Never call
    // into an executor with the session lock held.
    fn ready_transition(&self, session: &mut Session, was_idle: bool) -> Option<Waker> {
        if was_idle && !session.idle() {
            self.changed.notify_one();
            session.async_owner.take()
        } else {
            None
        }
    }

    fn lock(&self) -> MutexGuard<'_, Option<Session>> {
        self.session.lock().unwrap_or_else(|e| e.into_inner())
    }
}

pub struct Router {
    shared: Arc<Shared>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

fn create(path: &Path, count: u32, temporary: bool) -> Result<Queue> {
    let open = if temporary {
        Queue::create_temporary
    } else {
        Queue::create
    };
    let mut n = count;
    loop {
        match open(path, n, SLOT_BYTES) {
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
        Self::open(paths, id, topics, slots, false)
    }

    /// A unique host session. Never replace existing queue files, and let
    /// Windows remove the mappings after a crash and the last client close.
    pub fn start_temporary(
        paths: [PathBuf; 4],
        id: String,
        topics: Vec<String>,
        slots: [u32; 4],
    ) -> Result<Self> {
        Self::open(paths, id, topics, slots, true)
    }

    fn open(
        paths: [PathBuf; 4],
        id: String,
        topics: Vec<String>,
        slots: [u32; 4],
        temporary: bool,
    ) -> Result<Self> {
        let inputs = [
            create(&paths[0], slots[0], temporary)?,
            create(&paths[1], slots[1], temporary)?,
        ];
        let wake = Arc::new([Wake::listen(&paths[0])?, Wake::listen(&paths[1])?]);
        let waiter = Arc::clone(&wake);
        let outputs = [
            create(&paths[2], slots[2], temporary)?,
            create(&paths[3], slots[3], temporary)?,
        ];
        let shared = Arc::new(Shared::default());
        *shared.lock() = Some(Session {
            wake,
            inputs,
            outputs: outputs.map(output::Lane::new),
            id,
            encoded: Vec::with_capacity(512),
            subscriptions: topics.into_iter().collect(),
            pending: VecDeque::new(),
            positions_ready: HashSet::new(),
            settings_exited: None,
            settings_drained: None,
            peers: HashMap::new(),
            owned: HashMap::new(),
            mouths: HashMap::new(),
            retired: HashMap::new(),
            settings: None,
            status: None,
            stopping: false,
            notified: false,
            async_owner: None,
            generation: 0,
            reliable_generation: 0,
            retry_ms: 0,
            next_cleanup: Instant::now(),
            stats: Stats::default(),
        });
        let state = Arc::clone(&shared);
        let worker = thread::Builder::new()
            .name("pet-ipc-router".into())
            .spawn(move || {
                loop {
                    let (delay, owner) = {
                        let mut guard = state.lock();
                        let Some(session) = guard.as_mut() else { break };
                        let before = session.idle();
                        let delay = session.pump();
                        let owner = state.ready_transition(session, before);
                        state.synced.notify_all();
                        (delay, owner)
                    };
                    if let Some(owner) = owner {
                        owner.wake();
                    }
                    // Compatibility sweep for pre-notifier binaries and killed writers.
                    Wake::wait(&waiter, delay);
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
        let empty = session.idle();
        let result = f(session);
        let owner = self.shared.ready_transition(session, empty);
        drop(state);
        if let Some(owner) = owner {
            owner.wake();
        }
        Ok(result)
    }

    /// Owner commands never loop back into the inbound queues. Only committed
    /// settings/status may be cached, not requests, plugin messages or receipts.
    pub fn publish(&self, line: &str, exclude: &str, replay: bool) -> Result<bool> {
        let line = line.trim_end_matches(['\r', '\n']);
        let deadline = Instant::now() + Duration::from_millis(300);
        loop {
            // Owner calls report actual publication. Never sleep with the
            // session mutex held, or jump ahead of a queued native command.
            let result = self.with(|s| {
                if line == "SHUTDOWN" {
                    s.stopping = true;
                }
                // A committed configuration supersedes its predecessor even
                // when the control writer is busy. Never replay a stale patch.
                let snapshot = replay && matches!(split(line).0, "SETTINGS" | "SCREEN_STATUS");
                match s.send(line, exclude, snapshot) {
                    Ok(()) => {
                        if snapshot {
                            if s.outputs[1].pending() {
                                s.wake[1].signal();
                            }
                            match split(line).0 {
                                "SETTINGS" => s.settings = Some(line.to_owned()),
                                "SCREEN_STATUS" => s.status = Some(line.to_owned()),
                                _ => {}
                            }
                        }
                        Some(true)
                    }
                    Err(Error::InUse) if Instant::now() < deadline => None,
                    Err(error) => {
                        if snapshot {
                            if split(line).0 == "SETTINGS" {
                                s.settings = None;
                            } else {
                                s.status = None;
                            }
                        }
                        s.stats.publish_errors += 1;
                        eprintln!("pet-ipc: owner publish failed: {error}");
                        Some(false)
                    }
                }
            })?;
            if let Some(success) = result {
                return Ok(success);
            }
            thread::sleep(Duration::from_millis(1));
        }
    }

    pub fn subscribe(&self, topics: Vec<String>) -> Result<()> {
        self.with(|s| {
            s.subscriptions = topics.into_iter().collect();
            if !s.subscriptions.contains("NATIVE_EVENT") {
                for peer in s.peers.values_mut() {
                    peer.presentation = None;
                }
            }
        })
    }

    /// Readiness for the single async drain owner. A cancelled select branch
    /// leaves the events queued. A new poll either installs its own waker or
    /// sees the existing work immediately, even if no further traffic arrives.
    pub async fn ready(&self) -> Result<()> {
        std::future::poll_fn(|cx| {
            let mut guard = self.shared.lock();
            let Some(s) = guard.as_mut() else {
                return Poll::Ready(Err(Error::Detached));
            };
            if !s.idle() {
                return Poll::Ready(Ok(()));
            }
            if let Some(waker) = &mut s.async_owner {
                waker.clone_from(cx.waker());
            } else {
                s.async_owner = Some(cx.waker().clone());
            }
            Poll::Pending
        })
        .await
    }

    /// One outstanding notification at a time, even when the UI is paused.
    pub fn wait_ready(&self) -> bool {
        let mut state = self.shared.lock();
        while let Some(s) = state.as_mut() {
            if !s.idle() && !s.notified {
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
        self.barrier(false)
    }

    pub fn sync_settings(&self) -> Result<()> {
        self.barrier(true)
    }

    fn barrier(&self, settings_only: bool) -> Result<()> {
        let sequence = |s: &Session| {
            if settings_only {
                s.reliable_generation
            } else {
                s.generation
            }
        };
        let state = self.shared.lock();
        let session = state.as_ref().ok_or(Error::Detached)?;
        let generation = sequence(session);
        session.wake[0].signal();
        let (state, timeout) = self
            .shared
            .synced
            .wait_timeout_while(state, Duration::from_millis(500), |opt| {
                opt.as_ref().is_some_and(|s| sequence(s) == generation)
            })
            .unwrap_or_else(|e| e.into_inner());
        if timeout.timed_out() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "IPC snapshot timed out",
            )
            .into());
        }
        state.as_ref().map(|_| ()).ok_or(Error::Detached)
    }

    /// Preserve the current wizard's authority until we have seen every
    /// already committed command. A replaced child has no authority.
    pub fn settings_exited(&self, peer: String) -> Result<()> {
        self.with(|s| {
            s.settings_exited = Some(peer);
            s.wake[1].signal();
        })
    }

    pub fn drain(&self) -> Result<Vec<Event>> {
        self.with(|s| {
            s.notified = false;
            let mut events: Vec<_> = s.pending.drain(..).collect();
            for id in s.positions_ready.drain() {
                if let Some(data) = s.peers.get(&id).and_then(|p| p.position.as_ref()) {
                    events.push((id, format!("PEER_POS\t{data}")));
                }
            }
            if let Some(peer) = s.settings_drained.take() {
                events.push((peer, "SETTINGS_DRAINED".into()));
            }
            events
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
        let mut guard = self.worker.lock().unwrap_or_else(|e| e.into_inner());
        let Some(worker) = guard.take() else { return };
        let mut session = self.shared.lock().take();
        let owner = session.as_mut().and_then(|s| s.async_owner.take());
        if let Some(s) = &session {
            s.wake[0].signal();
        }
        self.shared.changed.notify_all();
        self.shared.synced.notify_all();
        if worker.join().is_err() {
            eprintln!("pet-ipc: worker panicked");
        }
        drop(session);
        drop(guard);
        if let Some(owner) = owner {
            owner.wake();
        }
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
