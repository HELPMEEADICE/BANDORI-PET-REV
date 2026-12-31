//! Console adapters for the runtime's existing IPC and stdio contracts.
pub mod codex;
pub mod filesystem;
pub mod mcp;

use pet_ipc::{message, paths, Queue};
use serde_json::{json, Value};
use std::{
    env, fs,
    path::{Path, PathBuf},
};

pub type Result<T> = std::result::Result<T, String>;

pub fn root() -> Result<PathBuf> {
    if let Some(root) = env::var_os("BANDORI_PET_ROOT") {
        return std::path::absolute(root).map_err(|_| "Invalid application root".into());
    }
    let exe = env::current_exe().map_err(|_| "Missing executable path")?;
    let bin = exe.parent().ok_or("Missing executable directory")?;
    Ok(bin
        .ancestors()
        .find(|p| p.join("outfit.json").is_file() && p.join("lang").is_dir())
        .unwrap_or(bin)
        .to_owned())
}

pub fn data_dir() -> Result<PathBuf> {
    if let Some(dir) = env::var_os("BANDORI_PET_DATA_DIR") {
        return std::path::absolute(dir).map_err(|_| "Invalid data directory".into());
    }
    let root = root()?;
    if cfg!(windows) || root.join("settings_process.py").is_file() {
        Ok(root)
    } else {
        Ok(pet_config::Paths::discover().root().to_owned())
    }
}

pub(crate) fn read_catalog(root: &Path, file: &str) -> Value {
    let path = root.join(file);
    if !path
        .metadata()
        .is_ok_and(|v| v.len() <= 8 * 1024 * 1024 && v.is_file())
    {
        return Value::Null;
    }
    fs::read(path)
        .ok()
        .and_then(|v| serde_json::from_slice(&v).ok())
        .unwrap_or_default()
}

pub fn publish(line: &str) -> Result<()> {
    if line.contains(['\r', '\n'])
        || !matches!(line.split('\t').next(), Some("AI_EVENT" | "ACTION" | "LIP"))
    {
        return Err("Invalid event".into());
    }
    let session = paths::session_name(&data_dir()?);
    let paths = paths::main_queue_paths(&session).map_err(|_| "Invalid IPC directory")?;
    let reliable = message::is_reliable(line);
    let sender = format!("oneshot-{}", std::process::id());
    let frame = message::encode(&sender, line, "", "", reliable);
    let mut queue =
        Queue::attach(&paths[reliable as usize], true).map_err(|_| "BandoriPet IPC unavailable")?;
    queue
        .publish(&frame)
        .map_err(|_| "BandoriPet IPC rejected the message".into())
}

pub fn ai_event(event: &Value) -> Result<()> {
    if !event.is_object() {
        return Err("Expected a JSON event object".into());
    }
    publish(&format!("AI_EVENT\t{event}"))
}

pub fn database_self_test() -> Result<()> {
    let dir = tempfile::Builder::new()
        .prefix("bandori-frozen-db-")
        .tempdir()
        .map_err(|_| "Cannot create test directory")?;
    let db = pet_db::Database::open(&dir.path().join("smoke.db"))
        .map_err(|_| "Cannot open native test database")?;
    let call = |op: &str, args: Value| {
        db.call(op, &args)
            .map_err(|_| format!("Database smoke failed in {op}"))
    };
    let id = call(
        "create_conversation",
        json!({"character":"中文・日本語🐈","title":"smoke"}),
    )?;
    let content = "冻结数据库测试🐈";
    call(
        "add_message",
        json!({"conversation_id":id,"role":"user","content":content,"reasoning_content":"","attachments_json":"[]","tool_trace_json":"{}"}),
    )?;
    let rows = call("get_messages", json!({"conversation_id":id}))?;
    if rows[0]["content"] != content || call("integrity_check", json!({}))? != "ok" {
        return Err("Frozen native database self-test failed".into());
    }
    drop(db);
    dir.close().map_err(|_| "Cannot remove test database")?;
    println!("Frozen database smoke passed: rust-pet-db");
    Ok(())
}
