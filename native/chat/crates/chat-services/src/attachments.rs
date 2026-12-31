use crate::{config::string, storage::unique_suffix, ChatService, Message, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use chrono::Local;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::{self, Read},
    path::{Path, PathBuf},
};

pub(crate) mod remote;

const MAX_BYTES: u64 = 25 * 1024 * 1024;
const INLINE_BYTES: u64 = 256 * 1024;

impl ChatService {
    fn attachment_dir(&self) -> Option<PathBuf> {
        let dir = &self.inner.attachments;
        let expected = dir.parent()?.canonicalize().ok()?.join("chat_attachments");
        let canonical = dir.canonicalize().ok()?;
        if canonical != expected || dir.symlink_metadata().ok()?.file_type().is_symlink() {
            return None;
        }
        Some(canonical)
    }

    /// Like the existing application, the database only references managed copies.
    /// Never send an arbitrary file path supplied by an imported database.
    pub(crate) fn safe_attachment(&self, item: &Value) -> Option<PathBuf> {
        if !matches!(string(&item["type"]), "image" | "file") {
            return None;
        }
        let original = Path::new(string(&item["path"]));
        if original.symlink_metadata().ok()?.file_type().is_symlink() {
            return None;
        }
        let path = original.canonicalize().ok()?;
        let base = self.attachment_dir()?;
        if path.parent() != Some(base.as_path())
            || !path.is_file()
            || path.metadata().ok()?.len() > MAX_BYTES
        {
            return None;
        }
        Some(path)
    }

    pub fn import_attachment(&self, src: &Path) -> Result<Value> {
        let input = File::open(src).map_err(|e| e.to_string())?;
        let meta = input.metadata().map_err(|e| e.to_string())?;
        if !meta.is_file() || meta.len() > MAX_BYTES {
            return Err("仅支持不超过 25 MB 的文件".into());
        }
        let ext = src
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_lowercase();
        let kind = if matches!(ext.as_str(), "jpg" | "jpeg" | "png" | "webp" | "gif") {
            "image"
        } else {
            "file"
        };
        let mime = mime_guess::from_path(src).first_or_octet_stream();
        let name = src.file_name().ok_or("文件名为空")?.to_string_lossy();
        fs::create_dir_all(&self.inner.attachments).map_err(|e| e.to_string())?;
        self.attachment_dir().ok_or("不安全的附件目录")?;
        let now = Local::now();
        let mut dest = self.inner.attachments.join(format!(
            "{}-{}",
            now.format("%Y%m%d%H%M%S"),
            unique_suffix()
        ));
        if !ext.is_empty() && ext.len() <= 32 && ext.chars().all(|c| c.is_ascii_alphanumeric()) {
            dest.set_extension(ext);
        }
        let mut file = File::create_new(&dest).map_err(|e| e.to_string())?;
        let copied = io::copy(&mut input.take(MAX_BYTES + 1), &mut file);
        drop(file);
        if !matches!(copied,Ok(n) if n<=MAX_BYTES) {
            let _ = fs::remove_file(&dest);
            return Err(copied
                .err()
                .map(|e| e.to_string())
                .unwrap_or_else(|| "文件超过 25 MB".into()));
        }
        Ok(
            json!({"type":kind,"name":name.chars().take(240).collect::<String>(),"path":dest,
            "size":meta.len(),"mime":mime.as_ref(),"uploaded_at":now.format("%Y-%m-%d %H:%M:%S").to_string()}),
        )
    }

    /// Only consider paths explicitly recorded on the removed rows, never a
    /// directory sweep. This leaves pending imports and unrelated files alone.
    /// A failed reference check always preserves the file.
    pub(crate) fn release_attachments(&self, removed: &Value) {
        let Some(base) = self.attachment_dir() else {
            return;
        };
        let mut candidates = HashMap::new();
        for record in removed.as_array().into_iter().flatten() {
            let payload = record
                .as_str()
                .unwrap_or_else(|| string(&record["attachments_json"]));
            let Ok(items) = serde_json::from_str::<Vec<Value>>(payload) else {
                continue;
            };
            for item in items {
                let Some(path) = self.safe_attachment(&item) else {
                    continue;
                };
                let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                    continue;
                };
                let Some((stamp, suffix)) = stem.split_once('-') else {
                    continue;
                };
                // Qt used ten random hex digits. Rust appends process,
                // timestamp and sequence hex digits to the same date prefix.
                if stamp.len() != 14
                    || !stamp.bytes().all(|b| b.is_ascii_digit())
                    || !(10..=40).contains(&suffix.len())
                    || !suffix.bytes().all(|b| b.is_ascii_hexdigit())
                {
                    continue;
                }
                if let Some(key) = path.file_name().and_then(|s| s.to_str()) {
                    candidates.insert(key.to_lowercase(), path);
                }
            }
        }
        if candidates.is_empty() {
            return;
        }
        // A chat avatar or another setting may reuse an imported copy.
        let Ok(_guard) = pet_config::AppConfigTransaction::begin(&self.inner.config) else {
            return;
        };
        let Ok(cfg) = self.settings() else { return };
        let cfg = cfg.to_string().to_lowercase();
        candidates.retain(|key, _| !cfg.contains(key));
        if candidates.is_empty() {
            return;
        }
        let _ = self.inner.db.with_connection(|db| {
            pet_db::Database::transaction(db, true, |tx| {
                let mut query = tx.prepare(
                    "SELECT attachments_json FROM messages WHERE attachments_json!=''
                UNION ALL SELECT attachments_json FROM group_messages WHERE attachments_json!=''",
                )?;
                let mut rows = query.query([])?;
                while let Some(row) = rows.next()? {
                    let raw: String = row.get(0)?;
                    // Check references across all profiles and both tables. Treat
                    // malformed legacy records conservatively, retaining copies.
                    let Ok(items) = serde_json::from_str::<Vec<Value>>(&raw) else {
                        return Ok(());
                    };
                    for item in items {
                        let key = string(&item["path"])
                            .rsplit(['/', '\\'])
                            .next()
                            .unwrap_or_default()
                            .to_lowercase();
                        candidates.remove(&key);
                    }
                    if candidates.is_empty() {
                        return Ok(());
                    }
                }
                if self.attachment_dir().as_ref() != Some(&base) {
                    return Ok(());
                }
                for path in candidates.values() {
                    if path.parent() == Some(base.as_path())
                        && path.symlink_metadata().is_ok_and(|meta| meta.is_file())
                    {
                        let _ = fs::remove_file(path);
                    }
                }
                Ok(())
            })
        });
    }

    /// Inspect only the images explicitly attached to this turn. The
    /// auxiliary endpoint must never receive history, other text files,
    /// system prompts, tools, previous observations or desktop snapshots.
    pub(crate) async fn attachment_summary(
        &self,
        cfg: &Value,
        msg: &Message,
    ) -> Result<Option<String>> {
        if cfg["llm_aux_vision_fallback_enabled"] != true
            || string(&cfg["llm_aux_model_id"]).is_empty()
        {
            return Ok(None);
        }
        let images = Message {
            attachments: msg
                .attachments
                .iter()
                .filter(|item| {
                    item["type"] == "image"
                        && string(&item["vision_summary"]).is_empty()
                        && string(&item["vision_error"]).is_empty()
                })
                .cloned()
                .collect(),
            ..Default::default()
        };
        if images.attachments.is_empty() {
            return Ok(None);
        }
        let content = self.content_parts(&images, String::new(), true)?;
        let urls = content
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|part| part["image_url"]["url"].as_str())
            .collect::<Vec<_>>();
        if urls.len() != images.attachments.len() {
            return Err("图片附件失效，请重新添加".into());
        }
        let summary = pet_agent::vision(
            cfg,
            true,
            &urls,
            &msg.content,
            std::time::Duration::from_secs(120),
        )
        .await?;
        Ok(Some(summary.chars().take(6000).collect()))
    }

    pub(crate) fn content_parts(
        &self,
        msg: &Message,
        mut text: String,
        raw: bool,
    ) -> Result<Value> {
        let mut images = Vec::new();
        for item in &msg.attachments {
            let Some(path) = self.safe_attachment(item) else {
                continue;
            };
            let name = string(&item["name"]);
            let mime = mime_guess::from_path(&path).first_or_octet_stream();
            if item["type"] == "image" {
                let note = [
                    string(&item["vision_summary"]),
                    string(&item["vision_error"]),
                ]
                .into_iter()
                .find(|v| !v.is_empty());
                if let Some(note) = note {
                    text.push_str(&format!("\n\n【快速视觉模型观察】\n{name}：{note}"));
                } else if raw && mime.type_() == "image" {
                    let mut data = Vec::new();
                    File::open(path)
                        .and_then(|f| f.take(MAX_BYTES + 1).read_to_end(&mut data))
                        .map_err(|e| e.to_string())?;
                    if data.len() as u64 > MAX_BYTES {
                        return Err("图片超出大小限制".into());
                    }
                    let url = format!("data:{mime};base64,{}", STANDARD.encode(data));
                    images.push(json!({"type":"image_url","image_url":{"url":url}}));
                }
            } else {
                text.push_str(&format!(
                    "\n\n【文件附件】\n文件名：{name}\nMIME：{mime}\n大小：{} B",
                    item["size"]
                ));
                if mime.type_() == "text"
                    || matches!(
                        mime.subtype().as_str(),
                        "json" | "xml" | "javascript" | "toml" | "yaml" | "x-yaml"
                    )
                {
                    let mut data = Vec::new();
                    File::open(path)
                        .and_then(|f| f.take(INLINE_BYTES + 1).read_to_end(&mut data))
                        .map_err(|e| e.to_string())?;
                    let truncated = data.len() as u64 > INLINE_BYTES;
                    data.truncate(INLINE_BYTES as usize);
                    let decoded = match std::str::from_utf8(&data) {
                        Ok(s) => std::borrow::Cow::Borrowed(s.trim_start_matches('\u{feff}')),
                        Err(_) => encoding_rs::GB18030.decode(&data).0,
                    };
                    text.push_str("\n内容：\n");
                    text.push_str(&decoded);
                    if truncated {
                        text.push_str("\n[内容已截断]")
                    }
                }
            }
        }
        if images.is_empty() {
            return Ok(Value::String(text));
        }
        images.insert(0, json!({"type":"text","text":text}));
        Ok(Value::Array(images))
    }
}
