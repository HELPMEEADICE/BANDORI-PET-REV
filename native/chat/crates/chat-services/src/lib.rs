//! Non-UI services shared by the main chat and compact pet windows.
//! The worker owns network I/O. Consumers drain a receiver on their own event loop.
mod asr;
mod attachments;
mod commands;
mod computer;
mod config;
mod model;
mod prompt;
mod storage;
#[cfg(test)]
mod tests;
mod tools;
mod voice;
mod web;

use pet_db::Database;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{collections::HashMap, path::PathBuf, sync::Arc};

pub use asr::{asr_microphones, devices::asr_devices, test_microphone};
pub use attachments::remote::PendingImage;
pub use commands::SavedSetting;
pub use model::{CancelToken, Reply, ReplyEvents};
pub use pet_speech::SpeechInput;
pub use voice::VoiceEvent;

pub type Result<T> = std::result::Result<T, String>;

#[derive(Clone)]
pub struct ChatService {
    inner: Arc<Inner>,
    plugins: Option<Arc<tools::PluginTools>>,
}

struct Inner {
    turns: Arc<tokio::sync::Semaphore>,
    memory: Arc<tokio::sync::Semaphore>,
    lifetime: tokio::sync::watch::Sender<()>,
    db: Database,
    connection_id: String,
    config: PathBuf,
    assets: PathBuf,
    prompts: pet_agent::PromptStore,
    attachments: PathBuf,
    names: HashMap<String, String>,
    user_key: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct Conversation {
    pub id: String,
    pub members: Vec<String>,
    pub title: String,
    pub user_key: String,
    pub updated_at: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct Message {
    pub id: i64,
    pub role: String,
    pub character: String,
    pub content: String,
    pub reasoning: String,
    pub created_at: String,
    pub attachments: Vec<Value>,
    pub tool_trace: Value,
}

impl Message {
    pub fn speech_emotion(&self) -> &str {
        self.tool_trace["emotion_text"].as_str().unwrap_or_default()
    }
}

#[derive(Clone, Debug)]
pub enum ReplyEvent {
    Local {
        text: String,
        settings: Option<SavedSetting>,
    },
    Poke {
        character: String,
        message: String,
    },
    UserSaved(Message),
    Started {
        character: String,
    },
    Delta {
        text: String,
        reasoning: String,
    },
    AssistantSaved(Message),
    Done,
    Cancelled,
    Error(String),
}
