//! Synchronous local RPC for isolated WASM and Lua workers.
pub use crate::MAX_MESSAGE_BYTES as MAX_MESSAGE;
use crate::{
    decode, event_message, read_frame, request_message, response_message, write_frame,
    PendingRequests,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    env,
    sync::mpsc::{self, RecvTimeoutError, SyncSender},
    time::Duration,
};

#[cfg(windows)]
type Stream = std::fs::File;
#[cfg(unix)]
type Stream = std::os::unix::net::UnixStream;

pub struct Peer {
    stream: Stream,
    callback_prefix: String,
    next_id: u64,
    requests: PendingRequests,
    pending: VecDeque<Vec<u8>>,
    deadline: SyncSender<Option<Duration>>,
}

// Windows synchronous pipe operations have no portable socket timeout.
// A stalled host call must also be bounded for fire-and-forget notifications.
fn watchdog(language: &str) -> SyncSender<Option<Duration>> {
    let (tx, rx) = mpsc::sync_channel(2);
    let language = language.to_ascii_uppercase();
    std::thread::spawn(move || {
        while let Ok(Some(timeout)) = rx.recv() {
            if let Err(RecvTimeoutError::Timeout) = rx.recv_timeout(timeout) {
                eprintln!("{language} host RPC timed out");
                std::process::exit(70);
            }
        }
    });
    tx
}

#[cfg(test)]
mod tests;

impl Peer {
    pub fn connect(plugin_id: &str, language: &str) -> Result<Self> {
        let name = env::var("BANDORI_PLUGIN_RPC_NAME")?;
        let token = env::var("BANDORI_PLUGIN_RPC_TOKEN")?;
        ensure!(
            !token.is_empty() && !name.is_empty(),
            "missing plugin RPC environment"
        );
        #[cfg(windows)]
        let stream = {
            let deadline = std::time::Instant::now() + Duration::from_secs(5);
            loop {
                match std::fs::OpenOptions::new()
                    .read(true)
                    .write(true)
                    .open(&name)
                {
                    Ok(stream) => break stream,
                    // ERROR_PIPE_BUSY while the server opens its next instance.
                    Err(e)
                        if e.raw_os_error() == Some(231)
                            && std::time::Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10))
                    }
                    Err(e) => return Err(e.into()),
                }
            }
        };
        #[cfg(unix)]
        let stream = Stream::connect(name)?;
        let mut peer = Self {
            stream,
            callback_prefix: format!("{language}:{plugin_id}:"),
            next_id: 0,
            requests: PendingRequests::default(),
            pending: VecDeque::new(),
            deadline: watchdog(language),
        };
        let auth = peer.request(
            "auth",
            &json!({
                "role":"plugin", "plugin_id":plugin_id, "token":token,
            }),
            5,
        )?;
        ensure!(
            auth["result"]["ok"] == true && auth["result"]["identity"] == plugin_id,
            "plugin RPC authentication failed"
        );
        Ok(peer)
    }

    pub fn receive(&mut self) -> Result<Value> {
        let data = match self.pending.pop_front() {
            Some(frame) => frame,
            None => read_frame(&mut self.stream)?,
        };
        Ok(decode(&data)?)
    }

    pub fn notify(&mut self, method: &str, params: &Value) -> Result<()> {
        Ok(write_frame(
            &mut self.stream,
            &event_message(method, params.clone()),
        )?)
    }

    pub fn reply(&mut self, id: &Value, result: Value) -> Result<()> {
        let id = id.as_str().context("missing RPC id")?;
        Ok(write_frame(
            &mut self.stream,
            &response_message(id, result, None),
        )?)
    }

    pub fn reject(&mut self, id: &Value, code: &str, message: &str) -> Result<()> {
        let id = id.as_str().context("missing RPC id")?;
        let error = json!({"code":code, "message":message});
        Ok(write_frame(
            &mut self.stream,
            &response_message(id, Value::Null, Some(error)),
        )?)
    }

    pub fn callback_id<'a>(&self, id: &'a str) -> Result<&'a str> {
        id.strip_prefix(&self.callback_prefix)
            .context("callback belongs to a different plugin")
    }

    pub fn capability(&mut self, method: &str, mut params: Value) -> Result<Value> {
        if method == "log.write" {
            return self.request(method, &json!({
                "level":params["level"].as_str().unwrap_or("info").chars().take(16).collect::<String>(),
                "message":params["message"].as_str().unwrap_or_default().chars().take(65_536).collect::<String>()
            }), 10);
        }
        // The component bridge resolves commands and tools by ID across all
        // plugins. Scope guest-local IDs before forwarding registrations.
        let key = match method {
            "events.subscribe" | "events.unsubscribe" => Some("subscription_id"),
            "commands.register"
            | "commands.unregister"
            | "tools.register"
            | "tools.unregister"
            | "services.register" => Some("registration_id"),
            _ => None,
        };
        if let Some(key) = key {
            let id = params[key].as_str().unwrap_or_default();
            if id.is_empty() || id.len() > 128 {
                return Ok(json!({"error":{
                    "code":"invalid_params", "message":format!("{key} must be a string of 1–128 bytes")
                }}));
            }
            params[key] = Value::String(format!("{}{id}", self.callback_prefix));
        }
        self.request(
            method,
            &params,
            if method == "network.request" { 30 } else { 10 },
        )
    }

    fn request(&mut self, method: &str, params: &Value, seconds: u64) -> Result<Value> {
        self.next_id = self.next_id.checked_add(1).context("RPC ID exhausted")?;
        let id = self.next_id.to_string();
        self.requests.begin(&id, seconds * 1000)?;
        self.deadline.send(Some(Duration::from_secs(seconds)))?;
        write_frame(
            &mut self.stream,
            &request_message(&id, method, params.clone()),
        )?;
        loop {
            let frame = read_frame(&mut self.stream)?;
            let mut msg = decode(&frame)?;
            match msg["kind"].as_str() {
                Some("response") => {
                    let response_id = msg["id"].as_str().context("missing RPC id")?;
                    ensure!(
                        self.requests.complete(response_id)?,
                        "unexpected RPC response id"
                    );
                    self.deadline.send(None)?;
                    return Ok(if msg["error"].is_object() {
                        json!({"error":msg["error"].take()})
                    } else {
                        json!({"result":msg["result"].take()})
                    });
                }
                Some("request") if msg["method"] != "plugin.shutdown" => {
                    // A service/event may synchronously call back into its own
                    // plugin. Don't block both peers or re-enter guest memory.
                    if msg["method"] == "plugin.ping" {
                        self.reply(&msg["id"], json!({"ok":true}))?;
                    } else {
                        self.reject(&msg["id"], "plugin_busy", "Plugin callback already running")?;
                    }
                }
                _ => {
                    ensure!(self.pending.len() < 16, "too many pending plugin events");
                    self.pending.push_back(frame);
                }
            }
        }
    }
}
