//! Reuse the shipped translation files without embedding whole Qt catalogues.
use serde_json::Value;
use std::{env, error::Error, fs, path::PathBuf};

fn main() -> Result<(), Box<dyn Error>> {
    let root = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").ok_or("missing manifest")?)
        .join("../../../../lang");
    println!("cargo:rerun-if-changed={}", root.display());
    let mut translations = serde_json::Map::new();
    for entry in fs::read_dir(root)? {
        let p = entry?.path();
        if p.extension().is_none_or(|v| v != "json") {
            continue;
        }
        let key = p
            .file_stem()
            .and_then(|v| v.to_str())
            .ok_or("invalid language tag")?;
        let mut data: serde_json::Map<String, Value> =
            serde_json::from_slice(&fs::read(p.as_path())?)?;
        data.retain(|k, _| {
            k.starts_with("Relationship.")
                || [
                    "Reminder.",
                    "ReminderCore.",
                    "ChatIntegration.",
                    "ChatCommand.",
                    "ProactiveCare.",
                ]
                .iter()
                .any(|prefix| k.starts_with(prefix))
                || k.starts_with("AiEvent.")
                || k.starts_with("LLMErrorHint.")
                || k == "SettingsWindow.llm_history_message_limit_unlimited"
        });
        translations.insert(key.to_owned(), Value::Object(data));
    }
    if !translations.contains_key("zh_CN") {
        return Err("missing default language".into());
    }
    let output = PathBuf::from(env::var_os("OUT_DIR").ok_or("missing output path")?)
        .join("ai-language.json");
    fs::write(output, serde_json::to_vec(&translations)?)?;
    Ok(())
}
