use crate::{ChatService, Inner, Result};
use pet_config::{AppConfigTransaction, ConfigError};
use pet_db::Database;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs, io,
    path::Path,
    sync::Arc,
    time::{Duration, Instant},
};

pub(crate) fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}

fn decode(buf: &[u8]) -> Result<Value> {
    let v: Value = serde_json::from_slice(buf.strip_prefix(&[0xef, 0xbb, 0xbf]).unwrap_or(buf))
        .map_err(|e| format!("配置文件解析失败（行 {}，列 {}）", e.line(), e.column()))?;
    if !v.is_object() {
        return Err("配置文件根节点不是对象".into());
    }
    Ok(v)
}

fn config(path: &Path) -> Result<Value> {
    match fs::read(path) {
        Ok(data) => decode(&data),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(json!({})),
        Err(e) => Err(format!("无法读取配置文件：{e}")),
    }
}

fn first_profile(cfg: &Value) -> &str {
    [
        string(&cfg["user_profiles"][0]["key"]),
        string(&cfg["active_user_profile"]),
        string(&cfg["user_name"]),
        "__default__",
    ]
    .into_iter()
    .find(|s| !s.is_empty())
    .unwrap()
}

use pet_agent::user_key as user;

fn names(assets: &Path) -> HashMap<String, String> {
    let mut names = HashMap::new();
    for filename in ["outfit.json", "revue_starlight_outfit.json"] {
        if let Ok(v) = config(&assets.join(filename)) {
            if let Some(chars) = v["characters"].as_object() {
                for (key, info) in chars {
                    let display = string(&info["display"]);
                    if !display.is_empty() {
                        names.insert(key.clone(), display.to_owned());
                    }
                }
            }
        }
    }
    names
}

impl ChatService {
    pub fn open(config_path: &Path, db_path: &Path, assets: &Path) -> Result<Self> {
        let cfg = config(config_path)?;
        let db = Database::open(db_path).map_err(|e| e.to_string())?;
        db.call(
            "assign_legacy_chat_history_user",
            &json!({"user_key":first_profile(&cfg)}),
        )
        .map_err(|e| e.to_string())?;
        Ok(Self {
            plugins: None,
            inner: Arc::new(Inner {
                turns: Arc::new(tokio::sync::Semaphore::new(16)),
                memory: Arc::new(tokio::sync::Semaphore::new(4)),
                lifetime: tokio::sync::watch::channel(()).0,
                config: config_path.to_owned(),
                db,
                connection_id: crate::storage::unique_suffix(),
                assets: assets.to_owned(),
                prompts: pet_agent::PromptStore::new(assets.to_owned()),
                attachments: db_path
                    .parent()
                    .unwrap_or(Path::new("."))
                    .join("chat_attachments"),
                user_key: user(&cfg),
                names: names(assets),
            }),
        })
    }

    pub fn user_key(&self) -> &str {
        &self.inner.user_key
    }

    pub fn display_name<'a>(&'a self, character: &'a str) -> &'a str {
        self.inner
            .names
            .get(character)
            .map(String::as_str)
            .unwrap_or(character)
    }

    /// Returns the complete application settings. Never put this value into
    /// an event, IPC response or log; it includes local secrets.
    pub fn settings(&self) -> Result<Value> {
        let cfg = config(&self.inner.config)?;
        if user(&cfg) != self.user_key() {
            return Err("用户身份已切换，请重新打开聊天窗口".into());
        }
        Ok(cfg)
    }

    /// Read-modify-write under the same interprocess lock as the settings window.
    /// Keep unknown keys and runtime-owned fields intact.
    pub fn update_preferences(&self, patch: &Value) -> Result<()> {
        self.modify_config(|cfg| apply_preferences(cfg, patch))
    }

    /// Terminal window cleanup shares a bounded grace period with the owner.
    /// Retry transient contention using a fresh snapshot each time, without
    /// waiting the normal ten-second lock acquisition plus replacement retries.
    pub fn update_exit_preferences(&self, patch: &Value) -> Result<()> {
        self.update_exit_preferences_until(patch, Instant::now() + Duration::from_secs(3))
    }

    pub(crate) fn update_exit_preferences_until(
        &self,
        patch: &Value,
        deadline: Instant,
    ) -> Result<()> {
        loop {
            match AppConfigTransaction::try_begin(&self.inner.config) {
                Ok(transaction) => {
                    let mut cfg = self.locked_config(&transaction)?;
                    apply_preferences(&mut cfg, patch)?;
                    let bytes = serde_json::to_vec_pretty(&cfg).map_err(|_| "配置序列化失败")?;
                    match transaction.try_commit_and_inspect(&bytes, |_| ()) {
                        Ok(()) => return Ok(()),
                        Err(ConfigError::Replace { .. }) => {}
                        Err(_) => return Err("保存配置失败，请检查磁盘空间和写入权限".into()),
                    }
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) => {}
                Err(_) => return Err("无法锁定配置，保存失败".into()),
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err("退出时未能保存窗口设置，请检查文件占用和写入权限".into());
            }
            std::thread::sleep(remaining.min(Duration::from_millis(50)));
        }
    }

    fn locked_config(&self, transaction: &AppConfigTransaction<'_>) -> Result<Value> {
        let cfg = match transaction
            .read_current(false)
            .map_err(|_| "无法读取配置，保存失败")?
        {
            Some(data) => decode(&data)?,
            None => json!({}),
        };
        if user(&cfg) != self.user_key() {
            return Err("用户身份已更改".into());
        }
        Ok(cfg)
    }

    pub(crate) fn modify_config<T>(&self, edit: impl FnOnce(&mut Value) -> Result<T>) -> Result<T> {
        let transaction = AppConfigTransaction::begin(&self.inner.config)
            .map_err(|_| "无法锁定配置，保存失败")?;
        let mut cfg = self.locked_config(&transaction)?;
        let result = edit(&mut cfg)?;
        transaction
            .commit(&serde_json::to_vec_pretty(&cfg).map_err(|_| "配置序列化失败")?)
            .map_err(|_| "保存配置失败，请检查磁盘空间和写入权限")?;
        Ok(result)
    }
}

fn apply_preferences(cfg: &mut Value, patch: &Value) -> Result<()> {
    let items = patch.as_object().ok_or("无效的窗口设置")?;
    for (key, value) in items {
        if !(key.starts_with("chat_window_")
            || key.starts_with("group_chat_sidebar_")
            || key.starts_with("compact_ai_window_")
            || matches!(
                key.as_str(),
                "chat_avatar_paths" | "chat_display_names" | "pinned_chat_keys"
            ))
        {
            return Err("非聊天界面设置".into());
        }
        cfg[key] = value.clone();
    }
    Ok(())
}
