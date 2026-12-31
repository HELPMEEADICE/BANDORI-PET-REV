//! Plugin Protocol v1, independent of the worker transport and event loop.
mod frame;
mod pending;
#[cfg(feature = "worker")]
pub mod worker;

pub use frame::{decode, encode_message, read_frame, write_frame, FrameDecoder, FrameEncoder};
pub use pending::PendingRequests;
use serde_json::{json, Value};
use thiserror::Error;

pub const PROTOCOL_VERSION: u8 = 1;
pub const MAX_MESSAGE_BYTES: usize = 2 * 1024 * 1024;

#[derive(Debug, Error)]
pub enum Error {
    #[error("Plugin RPC frame has an invalid size")]
    Size,
    #[error("Plugin RPC message exceeds 2 MiB")]
    Oversized,
    #[error("Plugin RPC frame is not valid JSON at line {line}, column {column}")]
    Json { line: usize, column: usize },
    #[error("Plugin RPC message has an unsupported protocol version")]
    Version,
    #[error("Plugin RPC message has an invalid kind")]
    Kind,
    #[error("Plugin RPC request/response has an invalid id")]
    Id,
    #[error("Plugin RPC request/event has an invalid method")]
    Method,
    #[error("Plugin RPC response has an invalid error object")]
    RemoteError,
    #[error("Plugin RPC stream ended within a frame")]
    Truncated,
    #[error("Plugin RPC peer is disconnected")]
    Disconnected,
    #[error("RPC timeout must be positive and representable")]
    InvalidTimeout,
    #[error("Plugin RPC call timed out")]
    Timeout,
    #[error("Plugin RPC call already pending")]
    Duplicate,
    #[error("Too many pending plugin RPC calls")]
    Busy,
    #[error(transparent)]
    Io(#[from] std::io::Error),
}

fn valid(value: &str, limit: usize) -> bool {
    !value.is_empty() && value.chars().take(limit + 1).count() <= limit
}

fn validate(message: &Value) -> Result<(), Error> {
    if message.get("v").and_then(Value::as_u64) != Some(PROTOCOL_VERSION.into()) {
        return Err(Error::Version);
    }
    let kind = match message["kind"].as_str() {
        Some(k @ ("request" | "response" | "event")) => k,
        _ => return Err(Error::Kind),
    };
    if kind != "event" && !message["id"].as_str().is_some_and(|id| valid(id, 128)) {
        return Err(Error::Id);
    }
    if kind != "response" && !message["method"].as_str().is_some_and(|m| valid(m, 256)) {
        return Err(Error::Method);
    }
    if kind == "response" && message.get("error").is_some_and(|e| !e.is_object()) {
        return Err(Error::RemoteError);
    }
    Ok(())
}

pub fn request_message(id: &str, method: &str, params: Value) -> Value {
    let mut msg = json!({"v":PROTOCOL_VERSION, "id":id, "kind":"request", "method":method});
    msg["params"] = params;
    msg
}

pub fn event_message(method: &str, params: Value) -> Value {
    let mut msg = json!({"v":PROTOCOL_VERSION, "kind":"event", "method":method});
    msg["params"] = params;
    msg
}

pub fn response_message(id: &str, result: Value, error: Option<Value>) -> Value {
    let mut msg = json!({"v":PROTOCOL_VERSION, "id":id, "kind":"response"});
    if let Some(error) = error {
        msg["error"] = error;
    } else {
        msg["result"] = result;
    }
    msg
}
