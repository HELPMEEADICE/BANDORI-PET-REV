use serde_json::Value;
use std::path::PathBuf;

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Action {
    Chat,
    Settings,
    Exit,
    Resume,
    Displays,
    Toggle,
    Plugin(String, String),
}

#[derive(Clone)]
pub struct Spec {
    pub icon: PathBuf,
    pub tooltip: String,
    pub items: Vec<(String, Action, bool)>,
    pub hotkeys: Value,
}

pub fn language(tag: &str) -> &'static str {
    let lower = tag
        .split(['.', '@'])
        .next()
        .unwrap_or_default()
        .to_ascii_lowercase()
        .replace('-', " ");
    let mut parts = lower.split(['_', ' ']);
    match parts.next().unwrap_or_default() {
        "tw" | "hk" => "zh_TW",
        "zh" if parts.any(|v| matches!(v, "tw" | "hk" | "hant" | "mo")) => "zh_TW",
        "zh" | "cn" => "zh_CN",
        "ja" | "jp" => "ja",
        "ko" | "kr" => "ko",
        "de" => "de_DE",
        "es" => "es_ES",
        "fr" => "fr_FR",
        "pt" => "pt_PT",
        "ru" => "ru_RU",
        _ => "en_US",
    }
}

pub fn labels(root: &std::path::Path, tag: &str) -> Value {
    let locale = if tag.trim().is_empty() {
        system_language()
    } else {
        tag.into()
    };
    std::fs::read(
        root.join("lang")
            .join(format!("{}.json", language(&locale))),
    )
    .ok()
    .and_then(|bytes| serde_json::from_slice(&bytes).ok())
    .unwrap_or_default()
}

#[cfg(windows)]
#[path = "win_tray.rs"]
mod backend;
#[cfg(target_os = "linux")]
#[path = "linux_tray.rs"]
mod backend;
#[cfg(target_os = "macos")]
#[path = "mac_tray.rs"]
mod backend;
#[cfg(target_os = "macos")]
pub use backend::on_main_thread;
#[cfg(windows)]
use backend::system_language;
pub use backend::Tray;
#[cfg(not(windows))]
fn system_language() -> String {
    ["LC_ALL", "LC_MESSAGES", "LANG"]
        .into_iter()
        .filter_map(|k| std::env::var(k).ok())
        .find(|s| !s.is_empty())
        .unwrap_or_else(|| "en".into())
}

#[test]
fn localized_menus() {
    assert_eq!(language("zh-Hant-HK"), "zh_TW");
    assert_eq!(language("zh_CN.UTF-8"), "zh_CN");
    assert_eq!(language("ja_JP"), "ja");
    assert_eq!(language("../bad"), "en_US");
}
