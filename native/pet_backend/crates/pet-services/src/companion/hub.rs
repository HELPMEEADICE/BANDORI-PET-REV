use super::{
    audio,
    auth::{Attempts, Device},
    Endpoint, Result,
};
use crate::context::Context;
use serde_json::Value;
use std::{
    collections::HashMap,
    net::IpAddr,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
};
use tokio::sync::{mpsc, watch, Semaphore};
use uuid::Uuid;

/// One registration per authenticated device. The registry is held only for
/// bounded, in-memory operations. Never hold a guard across a device send.
pub(super) struct Hub {
    pub ctx: Context,
    permit: crate::Permit,
    pub endpoint: Endpoint,
    attempts: Mutex<Attempts>,
    clients: Mutex<HashMap<String, Peer>>,
    changed: watch::Sender<()>,
    event_seq: AtomicU64,
    rpc_seq: AtomicU64,
    pub audio: Mutex<audio::Streams>,
    pub decoded: Arc<Semaphore>,
}

pub(super) enum Push {
    Update(&'static str, Arc<Value>, crate::Permit),
    Speech(audio::Decoded),
}

struct Peer {
    key: Uuid,
    client: Arc<Device>,
    ready: bool,
    events: mpsc::Sender<Push>,
    close: watch::Sender<u16>,
}
impl Peer {
    fn send(&self, message: Push) {
        if self.events.try_send(message).is_err() {
            self.close.send_replace(1013);
        }
    }
}

pub(super) struct Session {
    pub hub: Arc<Hub>,
    pub client: Arc<Device>,
    pub key: Uuid,
    pub events: mpsc::Receiver<Push>,
    pub close: watch::Receiver<u16>,
}

impl Hub {
    pub fn new(ctx: Context, endpoint: Endpoint) -> Arc<Self> {
        Arc::new(Self {
            permit: ctx.routes.companion.issue(),
            ctx,
            endpoint,
            attempts: Mutex::default(),
            clients: Mutex::default(),
            changed: watch::channel(()).0,
            event_seq: AtomicU64::new(0),
            rpc_seq: AtomicU64::new(0),
            audio: Mutex::default(),
            decoded: Arc::new(Semaphore::new(2)),
        })
    }

    pub fn active(&self) -> bool {
        self.permit.valid() && !self.ctx.stopped() && self.endpoint.matches(&self.ctx.cfg())
    }

    pub fn allow_pair(&self, ip: IpAddr) -> bool {
        self.attempts
            .lock()
            .is_ok_and(|mut attempts| attempts.allow(ip))
    }

    pub fn next_event(&self) -> u64 {
        self.event_seq.fetch_add(1, Ordering::Relaxed) + 1
    }
    pub fn next_call(&self) -> u64 {
        self.rpc_seq.fetch_add(1, Ordering::Relaxed) + 1
    }

    pub fn changed(&self) -> watch::Receiver<()> {
        self.changed.subscribe()
    }
    pub fn has_clients(&self, profile: &str) -> bool {
        self.clients.lock().is_ok_and(|rows| {
            rows.values().any(|peer| {
                peer.ready && peer.client.permit.valid() && peer.client.profile == profile
            })
        })
    }

    pub fn listen(self: &Arc<Self>, client: Arc<Device>) -> Result<Session> {
        let (sink, events) = mpsc::channel(16);
        let (signal, close) = watch::channel(0);
        let key = Uuid::new_v4();
        let peer = Peer {
            key,
            client: client.clone(),
            ready: false,
            events: sink,
            close: signal,
        };
        let existing = self
            .clients
            .lock()
            .map_err(|_| "UNAVAILABLE")?
            .insert(client.id.clone(), peer);
        if let Some(previous) = existing {
            previous.client.revoke();
            previous.close.send_replace(4001);
            self.cancel_audio(previous.key);
        }
        self.changed.send_replace(());
        Ok(Session {
            hub: self.clone(),
            client,
            key,
            events,
            close,
        })
    }

    pub fn publish(&self, profile: &str, event: &'static str, data: Value, permit: &crate::Permit) {
        let shared = Arc::new(data);
        if let Ok(clients) = self.clients.lock() {
            for peer in clients
                .values()
                .filter(|p| p.ready && p.client.permit.valid() && p.client.profile == profile)
            {
                peer.send(Push::Update(event, shared.clone(), permit.clone()));
            }
        }
    }

    pub fn send(&self, key: Uuid, message: Push) {
        if let Ok(clients) = self.clients.lock() {
            if let Some(peer) = clients
                .values()
                .find(|p| p.ready && p.client.permit.valid() && p.key == key)
            {
                peer.send(message);
            }
        }
    }

    pub fn close_all(&self) {
        if let Ok(clients) = self.clients.lock() {
            for peer in clients.values() {
                peer.client.revoke();
                peer.close.send_replace(1001);
            }
        }
    }
}

impl Session {
    pub fn current(&self) -> bool {
        *self.close.borrow() == 0
            && self.hub.active()
            && self.client.authorized(&self.hub.ctx.cfg())
            && self.hub.clients.lock().is_ok_and(|clients| {
                clients
                    .get(&self.client.id)
                    .is_some_and(|peer| peer.key == self.key)
            })
    }
    pub fn available(&self) -> bool {
        self.current() && self.client.profile == pet_agent::user_key(&self.hub.ctx.cfg())
    }
    pub fn ready(&self, ready: bool) {
        if let Ok(mut clients) = self.hub.clients.lock() {
            if let Some(peer) = clients
                .get_mut(&self.client.id)
                .filter(|p| p.key == self.key)
            {
                peer.ready = ready;
            }
        }
        self.hub.changed.send_replace(());
        if !ready {
            self.hub.cancel_audio(self.key);
        }
    }
}
impl Drop for Session {
    fn drop(&mut self) {
        self.client.revoke();
        if let Ok(mut clients) = self.hub.clients.lock() {
            if clients
                .get(&self.client.id)
                .is_some_and(|peer| peer.key == self.key)
            {
                clients.remove(&self.client.id);
            }
        }
        self.hub.cancel_audio(self.key);
        self.hub.changed.send_replace(());
    }
}
