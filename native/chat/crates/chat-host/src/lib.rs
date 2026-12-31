//! Process lifetime and routing for the Slint chat executable.
mod args;
mod host;
mod lip;
mod pipe;
pub use host::{focus_existing, Host};

use serde_json::Value;
use std::path::PathBuf;

#[derive(Debug, Default)]
pub struct Args {
    pub compact: bool,
    pub headless: bool,
    pub character: String,
    pub group_characters: Vec<String>,
    pub start_private_chat: bool,
    pub pet: [i32; 4],
    pub base_dir: PathBuf,
    pub data_dir: PathBuf,
    pub config: PathBuf,
    pub db: PathBuf,
    pub extra: Vec<String>,
    pub lock: Option<PathBuf>,
    pub queues: [Option<PathBuf>; 4],
    pub parent_pid: Option<u32>,
    pub stdio: bool,
}

#[derive(Debug, PartialEq)]
pub enum Event {
    Shutdown,
    Focus(String),
    /// A private parent request. Public IPC can focus a window but cannot
    /// acknowledge a sequence number on the parent's behalf.
    FocusRequest {
        character: String,
        seq: u64,
    },
    Settings,
    History(Value),
    Poke(Value),
    /// Shared state can move an existing bubble, never create one or run RPCs.
    PeerPosition(Value),
    Compact {
        character: String,
        command: String,
        data: Value,
    },
    Request {
        id: u64,
        source: String,
        method: String,
        params: Value,
    },
    Contributions(Value),
    PluginTools(Vec<Value>),
    ToolResult {
        request: u64,
        result: Result<Value, String>,
    },
}
