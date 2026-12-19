use crate::{ChatService, Inner, Result};
use pet_config::AppConfigTransaction;
use pet_db::Database;
use serde_json::{json, Value};
use std::{collections::HashMap, fs, path::Path, sync::Arc};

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

fn user(cfg: &Value) -> String {
    let role = string(&cfg["pov_role_character"]);
    if cfg["pov_mode"] == "role" && !role.is_empty() {
        return format!("__role__:{role}");
    }
    let active = string(&cfg["active_user_profile"]);
    if !active.is_empty()
        && cfg["user_profiles"]
            .as_array()
            .is_some_and(|rows| rows.iter().any(|v| string(&v["key"]) == active))
    {
        return active.to_string();
    }
    // user_key_from_config and the legacy migration use different fallbacks.
    let name = string(&cfg["user_name"]);
    if name.is_empty() {
        "__default__".into()
    } else {
        name.into()
    }
}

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
                config: config_path.to_owned(),
                db,
                assets: assets.to_owned(),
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
        let items = patch.as_object().ok_or("无效的窗口设置")?;
        self.modify_config(|cfg| {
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
        })
    }

    pub(crate) fn modify_config<T>(&self, edit: impl FnOnce(&mut Value) -> Result<T>) -> Result<T> {
        let transaction =
            AppConfigTransaction::begin(&self.inner.config).map_err(|e| e.to_string())?;
        let mut cfg = match transaction.read_current(false).map_err(|e| e.to_string())? {
            Some(data) => decode(&data)?,
            None => json!({}),
        };
        if user(&cfg) != self.user_key() {
            return Err("用户身份已更改".into());
        }
        let result = edit(&mut cfg)?;
        transaction
            .commit(&serde_json::to_vec_pretty(&cfg).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
        Ok(result)
    }
}
