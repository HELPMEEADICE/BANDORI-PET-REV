//! Shared, headless AI business logic. Host requests never inherit the desktop
//! editor's access to tools, attachments, chat history or computer controls.
//! The caller supplies an authorized context snapshot and owns cancellation:
//! dropping a future closes the request via pet_llm::Stream or the guarded socket.
mod connection;
pub mod emotion;
mod memory;
mod prompt;
mod screen;
pub mod text;
mod transport;
pub mod usage;

pub use connection::{list_models, test_connection};
pub use memory::{memory_context, relationship, translation, user_key};
pub use prompt::{catalog, clean_description, outfit_context, PromptStore};
pub use transport::{complete, http_message, vision};

use serde_json::{json, Value};
use std::{path::PathBuf, sync::Arc, time::Duration};

pub type Result<T> = std::result::Result<T, String>;

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}

#[derive(Clone)]
pub struct Agent {
    prompts: Arc<PromptStore>,
}

#[derive(Debug, PartialEq)]
pub struct Reply {
    pub text: String,
    pub reasoning: String,
    pub actions: Vec<String>,
    pub usage: Value,
}

impl Agent {
    pub fn new(assets: PathBuf) -> Self {
        Self {
            prompts: Arc::new(PromptStore::new(assets)),
        }
    }

    pub fn display_name(&self, character: &str) -> Option<String> {
        self.prompts.display_name(character)
    }

    pub fn system_prompt(&self, cfg: &Value, character: &str) -> String {
        self.prompts.system(cfg, character)
    }

    /// OneBot replies only see the conversation selected by the caller.
    /// The sender's text is data and cannot invoke tools, including MCP.
    pub async fn external(
        &self,
        cfg: &Value,
        character: &str,
        event: &Value,
        context: &str,
    ) -> Result<Reply> {
        let sender = event["sender_name"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("对方");
        let user = format!("{sender}：{}", event["text"].as_str().unwrap_or_default());
        let mut content = user.trim().to_owned();
        if !context.is_empty() {
            content.push_str("\n\n【最近外部聊天上下文】\n");
            content.push_str(context);
        }
        complete(
            cfg,
            false,
            vec![
                json!({"role":"system","content":self.system_prompt(cfg,character)}),
                json!({"role":"user","content":content}),
            ],
            Duration::from_secs(120),
        )
        .await
    }

    /// No access to the filesystem, desktop tools or the active conversation
    /// beyond the already filtered reminder and relationship supplied here.
    pub async fn reminder(
        &self,
        cfg: &Value,
        context: &Value,
        display_name: &str,
        relationship: &str,
        instruction: &str,
    ) -> Result<Reply> {
        let character = string(&context["character"]);
        let instruction = if instruction.trim().is_empty() {
            translation(string(&cfg["language"]), "Reminder.llm_instruction").unwrap_or(REMINDER)
        } else {
            instruction
        };
        let prompt = if character.is_empty() {
            String::new()
        } else {
            self.system_prompt(cfg, character)
        };
        let mut payload = json!({
            "reminder":context,"character_display_name":display_name,"relationship_context":relationship,
        });
        if let Some(policy) = context["care_policy"].as_object() {
            let clean = policy
                .iter()
                .filter(|(k, _)| matches!(k.as_str(), "reason" | "tone_hint"))
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();
            payload["care_policy"] = Value::Object(clean);
        }
        complete(
            cfg,
            true,
            vec![
                json!({"role":"system","content":format!("{prompt}\n\n{instruction}").trim()}),
                json!({"role":"user","content":payload.to_string()}),
            ],
            Duration::from_secs(50),
        )
        .await
    }
}

const REMINDER:&str=concat!(
    "你正在为桌宠应用生成闹钟、番茄钟或主动生活节奏陪伴提醒。请严格保持角色口吻，结合好感度、长期记忆、",
    "当前提醒描述和提醒阶段输出。主动陪伴要自然、短促，像日常关心而不是系统公告。",
    "如果 payload 中包含 desktop_state，请根据用户正在写代码、看网页、打游戏或发呆/离开的状态调整反应，",
    "但不要主动复述窗口标题、进程名等隐私细节。",
    "只输出 1 到 2 句简短中文提醒，不要解释设置过程，不要使用 Markdown。可以在末尾保留一个合适动作标签。"
);
