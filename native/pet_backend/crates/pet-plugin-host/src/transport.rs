//! Protocol v1 runs over an authenticated, local-only byte stream. A bounded
//! writer is independent from reading replies, so a nested service call can
//! finish while its caller is awaiting a callback.
use crate::{error::denied, supervisor::Supervisor, Error, Result};
use pet_plugin_rpc::{
    decode, encode_message, event_message, request_message, response_message, PendingRequests,
    MAX_MESSAGE_BYTES,
};
use serde_json::{json, Value};
use std::{
    cell::{Cell, RefCell},
    collections::HashMap,
    rc::Rc,
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    sync::{mpsc, oneshot, Notify, OwnedSemaphorePermit, Semaphore},
    time::timeout,
};

#[cfg(windows)]
use tokio::net::windows::named_pipe::{NamedPipeServer as Stream, ServerOptions};
#[cfg(unix)]
use tokio::net::{UnixListener, UnixStream as Stream};

pub struct Listener {
    pub endpoint: String,
    #[cfg(windows)]
    pipe: Stream,
    #[cfg(unix)]
    socket: UnixListener,
    #[cfg(unix)]
    _dir: tempfile::TempDir,
}

impl Listener {
    #[cfg(windows)]
    pub fn bind() -> Result<Self> {
        let endpoint = format!(r"\\.\pipe\BandoriPet-plugins-{}", crate::credential()?);
        let pipe = ServerOptions::new()
            .first_pipe_instance(true)
            .reject_remote_clients(true)
            .create(&endpoint)?;
        Ok(Self { endpoint, pipe })
    }
    #[cfg(unix)]
    pub fn bind() -> Result<Self> {
        use std::os::unix::fs::PermissionsExt;
        // macOS has a very short sockaddr_un path limit. A private directory
        // keeps the socket name short and removes it on normal shutdown.
        let dir = tempfile::Builder::new().prefix("bp-").tempdir_in("/tmp")?;
        std::fs::set_permissions(dir.path(), std::fs::Permissions::from_mode(0o700))?;
        let path = dir.path().join("rpc");
        let socket = UnixListener::bind(&path)?;
        Ok(Self {
            endpoint: path.to_string_lossy().into_owned(),
            socket,
            _dir: dir,
        })
    }
    #[cfg(windows)]
    pub async fn accept(&mut self) -> Result<Stream> {
        self.pipe.connect().await?;
        let next = ServerOptions::new()
            .reject_remote_clients(true)
            .create(&self.endpoint)?;
        Ok(std::mem::replace(&mut self.pipe, next))
    }
    #[cfg(unix)]
    pub async fn accept(&mut self) -> Result<Stream> {
        Ok(self.socket.accept().await?.0)
    }
}

async fn receive(reader: &mut (impl AsyncRead + Unpin)) -> Result<Value> {
    let length = reader.read_u32().await? as usize;
    if !(1..=MAX_MESSAGE_BYTES).contains(&length) {
        return Err(pet_plugin_rpc::Error::Size.into());
    }
    let mut bytes = vec![0; length];
    reader.read_exact(&mut bytes).await?;
    Ok(decode(&bytes)?)
}

type Outbound = (Vec<u8>, OwnedSemaphorePermit);

pub struct Peer {
    pub key: u64,
    pub identity: String,
    pub component: bool,
    pub handling: Cell<u32>,
    tx: mpsc::Sender<Outbound>,
    budget: Arc<Semaphore>,
    seq: Cell<u64>,
    pending: RefCell<PendingRequests>,
    waiters: RefCell<HashMap<String, oneshot::Sender<Result<Value>>>>,
    closed: Notify,
    notification_pending: Cell<bool>,
    checking: Cell<bool>,
}

impl Peer {
    pub fn close(&self) {
        self.pending.borrow_mut().disconnect();
        self.waiters.borrow_mut().clear();
        self.closed.notify_one();
    }

    fn send(&self, message: Value) -> Result<()> {
        let bytes = encode_message(&message)?;
        let permit = self
            .budget
            .clone()
            .try_acquire_many_owned(bytes.len() as u32)
            .map_err(|_| Error::Busy)?;
        self.tx.try_send((bytes, permit)).map_err(|e| match e {
            mpsc::error::TrySendError::Closed(_) => Error::Disconnected,
            mpsc::error::TrySendError::Full(_) => Error::Busy,
        })
    }

    pub fn notify(&self, method: &str, params: Value) -> Result<()> {
        self.send(event_message(method, params))
    }

    /// A fire-and-forget callback can pin a guest forever even when no further
    /// hooks arrive. Flush one ping behind a batch, without a permanent timer
    /// or a new task per event. The component protocol does not require ping.
    pub fn notify_callback(self: &Rc<Self>, params: Value) -> Result<()> {
        self.notify("callback.notify", params)?;
        if self.component {
            return Ok(());
        }
        self.notification_pending.set(true);
        if !self.checking.replace(true) {
            let peer = self.clone();
            tokio::task::spawn_local(async move {
                while peer.notification_pending.get() {
                    tokio::time::sleep(Duration::from_millis(250)).await;
                    peer.notification_pending.set(false);
                    match peer
                        .call("plugin.ping", json!({}), Duration::from_secs(10))
                        .await
                    {
                        Ok(reply) if reply["ok"] == true => {}
                        _ => {
                            peer.close();
                            break;
                        }
                    }
                }
                peer.checking.set(false);
            });
        }
        Ok(())
    }

    pub async fn call(&self, method: &str, params: Value, wait: Duration) -> Result<Value> {
        let seq = self.seq.get().checked_add(1).ok_or(Error::Disconnected)?;
        self.seq.set(seq);
        let id = seq.to_string();
        let (tx, rx) = oneshot::channel();
        self.pending
            .borrow_mut()
            .begin(&id, wait.as_millis() as u64)?;
        self.waiters.borrow_mut().insert(id.clone(), tx);
        // A cancelled host task must not retain a waiter or consume an ID slot.
        struct Cancellation<'a>(&'a Peer, &'a str);
        impl Drop for Cancellation<'_> {
            fn drop(&mut self) {
                self.0.pending.borrow_mut().cancel(self.1);
                self.0.waiters.borrow_mut().remove(self.1);
            }
        }
        let _cancel = Cancellation(self, &id);
        self.send(request_message(&id, method, params))?;
        timeout(wait, rx)
            .await
            .map_err(|_| Error::Timeout)?
            .map_err(|_| Error::Disconnected)?
    }

    fn response(&self, mut message: Value) {
        let Some(id) = message["id"].as_str() else {
            return;
        };
        let Some(tx) = self.waiters.borrow_mut().remove(id) else {
            return;
        };
        let result = match self.pending.borrow_mut().complete(id) {
            Ok(true) if message["error"].is_object() => {
                let err = &message["error"];
                Err(Error::remote(
                    err["code"].as_str().unwrap_or("handler_error"),
                    err["message"].as_str().unwrap_or("Plugin callback failed"),
                ))
            }
            Ok(true) => Ok(message["result"].take()),
            Err(pet_plugin_rpc::Error::Timeout) => Err(Error::Timeout),
            _ => Err(Error::Disconnected),
        };
        let _ = tx.send(result);
    }

    fn respond(&self, id: &str, result: Result<Value>) -> Result<()> {
        let message = match result {
            Ok(data) => response_message(id, data, None),
            Err(err) => response_message(id, Value::Null, Some(err.wire())),
        };
        match self.send(message) {
            Err(Error::Protocol(pet_plugin_rpc::Error::Oversized)) => self.send(response_message(
                id,
                Value::Null,
                Some(json!({"code":"response_limit","message":"Plugin response exceeds 2 MiB"})),
            )),
            other => other,
        }
    }
}

pub async fn connection(host: Rc<Supervisor>, key: u64, mut stream: Stream) -> Result<()> {
    let hello = timeout(Duration::from_secs(5), receive(&mut stream))
        .await
        .map_err(|_| Error::Timeout)??;
    if hello["kind"] != "request" || hello["method"] != "auth" {
        return Err(denied());
    }
    let id = hello["id"].as_str().ok_or_else(denied)?;
    let (component, identity) = match host.authenticate(key, &hello["params"]) {
        Ok(result) => result,
        Err(e) => {
            let message = response_message(id, Value::Null, Some(e.wire()));
            let _ = timeout(
                Duration::from_secs(1),
                stream.write_all(&encode_message(&message)?),
            )
            .await;
            return Err(e);
        }
    };
    let (tx, mut outgoing) = mpsc::channel(32);
    let peer = Rc::new(Peer {
        key,
        component,
        identity,
        handling: Cell::new(0),
        tx,
        seq: Cell::new(0),
        pending: RefCell::default(),
        waiters: RefCell::default(),
        budget: Arc::new(Semaphore::new(8 << 20)),
        closed: Notify::new(),
        notification_pending: Cell::new(false),
        checking: Cell::new(false),
    });
    peer.respond(
        id,
        Ok(json!({"ok":true,"protocol":1,"identity":peer.identity})),
    )?;
    host.connected(peer.clone());
    let (mut reader, mut writer) = tokio::io::split(stream);
    let read = async {
        let permits = Arc::new(Semaphore::new(16));
        loop {
            let mut msg = receive(&mut reader).await?;
            if msg["kind"] == "response" {
                peer.response(msg);
                continue;
            }
            let id = msg["id"].as_str().map(str::to_owned);
            let method = msg["method"].as_str().ok_or_else(denied)?.to_owned();
            let params = msg["params"].take();
            let Ok(permit) = permits.clone().try_acquire_owned() else {
                if let Some(id) = id {
                    peer.respond(&id, Err(Error::Busy))?;
                    continue;
                }
                return Err(Error::Busy);
            };
            let peer = peer.clone();
            let host = host.clone();
            tokio::task::spawn_local(async move {
                let _permit = permit;
                let result = host.handle(peer.clone(), &method, params).await;
                if let Some(id) = id {
                    if peer.respond(&id, result).is_err() {
                        peer.close();
                    }
                } else if let Err(error) = result {
                    tracing::debug!(code = error.code(), "Rejected plugin notification");
                }
            });
        }
    };
    let write = async {
        while let Some((bytes, _permit)) = outgoing.recv().await {
            timeout(Duration::from_secs(5), writer.write_all(&bytes))
                .await
                .map_err(|_| Error::Timeout)??;
        }
        Ok(())
    };
    let result = tokio::select! {
        result = read => result,
        result = write => result,
        () = peer.closed.notified() => Ok(()),
    };
    peer.close();
    host.disconnected(&peer);
    result
}
