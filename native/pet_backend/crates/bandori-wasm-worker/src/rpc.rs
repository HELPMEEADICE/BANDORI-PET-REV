//! Protocol v1, shared with plugin_system/protocol.py. The supervisor provides
//! QLocalServer::fullServerName (a named pipe on Windows, a socket on Unix).
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    env,
    io::{Read, Write},
    sync::mpsc::{self, RecvTimeoutError, Sender},
    time::Duration,
};

pub const MAX_MESSAGE: usize = 2 * 1024 * 1024;

#[cfg(windows)]
type Stream = std::fs::File;
#[cfg(unix)]
type Stream = std::os::unix::net::UnixStream;

pub struct Peer {
    stream: Stream,
    callback_prefix: String,
    next_id: u64,
    pending: VecDeque<Vec<u8>>,
    deadline: Sender<Option<Duration>>,
}

fn read_frame(stream: &mut impl Read) -> Result<Vec<u8>> {
    let mut header = [0; 4];
    stream.read_exact(&mut header)?;
    let size = u32::from_be_bytes(header) as usize;
    ensure!(
        (1..=MAX_MESSAGE).contains(&size),
        "invalid RPC frame length"
    );
    let mut bytes = vec![0; size];
    stream.read_exact(&mut bytes)?;
    Ok(bytes)
}

fn decode(bytes: &[u8]) -> Result<Value> {
    let message: Value = serde_json::from_slice(bytes)?;
    ensure!(message["v"] == 1, "unsupported plugin protocol");
    match message["kind"].as_str() {
        Some("request" | "response") => {
            let id = message["id"].as_str().context("missing RPC id")?;
            ensure!(!id.is_empty() && id.len() <= 128, "invalid RPC id");
        }
        Some("event") => (),
        _ => bail!("invalid RPC message kind"),
    }
    if message["kind"] != "response" {
        let method = message["method"].as_str().context("missing RPC method")?;
        ensure!(
            !method.is_empty() && method.len() <= 256,
            "invalid RPC method"
        );
    } else if let Some(error) = message.get("error") {
        ensure!(error.is_object(), "invalid RPC error");
    }
    Ok(message)
}

fn write_frame(stream: &mut impl Write, message: &Value) -> Result<()> {
    let mut frame = vec![0; 4];
    serde_json::to_writer(&mut frame, message)?;
    let size = frame.len() - 4;
    ensure!(size <= MAX_MESSAGE, "RPC message exceeds 2 MiB");
    frame[..4].copy_from_slice(&(size as u32).to_be_bytes());
    stream.write_all(&frame)?;
    Ok(())
}

// Windows synchronous pipe operations have no portable socket timeout.
// A stalled host call must also be bounded for fire-and-forget notifications.
fn watchdog() -> Sender<Option<Duration>> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        while let Ok(Some(timeout)) = rx.recv() {
            if let Err(RecvTimeoutError::Timeout) = rx.recv_timeout(timeout) {
                eprintln!("WASM host RPC timed out");
                std::process::exit(70);
            }
        }
    });
    tx
}

#[cfg(test)]
mod tests;

impl Peer {
    pub fn connect(plugin_id: &str) -> Result<Self> {
        let name = env::var("BANDORI_PLUGIN_RPC_NAME")?;
        let token = env::var("BANDORI_PLUGIN_RPC_TOKEN")?;
        ensure!(
            !token.is_empty() && !name.is_empty(),
            "missing plugin RPC environment"
        );
        #[cfg(windows)]
        let stream = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(name)?;
        #[cfg(unix)]
        let stream = Stream::connect(name)?;
        let mut peer = Self {
            stream,
            callback_prefix: format!("wasm:{plugin_id}:"),
            next_id: 0,
            pending: VecDeque::new(),
            deadline: watchdog(),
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

    pub fn next(&mut self) -> Result<Value> {
        let data = match self.pending.pop_front() {
            Some(frame) => frame,
            None => read_frame(&mut self.stream)?,
        };
        decode(&data)
    }

    pub fn notify(&mut self, method: &str, params: &Value) -> Result<()> {
        write_frame(
            &mut self.stream,
            &json!({
                "v":1, "kind":"event", "method":method, "params":params
            }),
        )
    }

    pub fn reply(&mut self, id: &Value, result: Value) -> Result<()> {
        write_frame(
            &mut self.stream,
            &json!({
                "v":1, "kind":"response", "id":id, "result":result
            }),
        )
    }

    pub fn reject(&mut self, id: &Value, code: &str, message: &str) -> Result<()> {
        write_frame(
            &mut self.stream,
            &json!({
                "v":1, "kind":"response", "id":id,
                "error":{"code":code, "message":message}
            }),
        )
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
        self.next_id += 1;
        let id = self.next_id.to_string();
        self.deadline.send(Some(Duration::from_secs(seconds)))?;
        write_frame(
            &mut self.stream,
            &json!({
                "v":1, "kind":"request", "id":id, "method":method, "params":params
            }),
        )?;
        loop {
            let frame = read_frame(&mut self.stream)?;
            let mut msg = decode(&frame)?;
            match msg["kind"].as_str() {
                Some("response") => {
                    ensure!(msg["id"] == id, "unexpected RPC response id");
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
                        self.reject(&msg["id"], "plugin_busy", "WASM callback already running")?;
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
