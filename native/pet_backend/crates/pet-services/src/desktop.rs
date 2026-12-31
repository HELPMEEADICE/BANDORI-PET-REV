//! Foreground classification is a local hint; it never authorizes a capture.
//! Titles, paths and process details must not appear in diagnostics or IPC.
use serde_json::{json, Value};

#[cfg(windows)]
mod windows;

pub(crate) struct State {
    pub category: &'static str,
    process: String,
    app: String,
    title: String,
}
impl State {
    #[cfg(test)]
    pub fn synthetic() -> Self {
        Self {
            category: "desktop",
            process: "sample.exe".into(),
            app: "sample".into(),
            title: "private title".into(),
        }
    }

    pub fn permitted_metadata(&self, cfg: &Value) -> Value {
        let mut data = json!({});
        if cfg["screen_awareness_include_process_name"] != false {
            data["process_name"] = json!(self.process);
            data["app_name"] = json!(self.app);
        }
        if cfg["screen_awareness_include_window_title"] == true {
            data["foreground_title"] = json!(self.title);
        }
        data
    }
}

pub(crate) fn state() -> State {
    #[cfg(windows)]
    let (process, app, title, idle) = windows::foreground();
    #[cfg(not(windows))]
    let (process, app, title, idle) = (String::new(), String::new(), String::new(), 0);
    State {
        category: classify(&process, &title, idle),
        process,
        app,
        title,
    }
}

fn classify(process: &str, title: &str, idle_seconds: u32) -> &'static str {
    if idle_seconds >= 180 {
        return "idle";
    }
    match process {
        "steam.exe"
        | "steamwebhelper.exe"
        | "epicgameslauncher.exe"
        | "riotclientservices.exe"
        | "leagueclient.exe"
        | "league of legends.exe"
        | "valorant-win64-shipping.exe"
        | "minecraft.exe"
        | "genshinimpact.exe"
        | "yuanshen.exe"
        | "starrail.exe"
        | "zenlesszonezero.exe"
        | "osu!.exe"
        | "bandoriclient.exe"
        | "unityplayer.dll" => return "gaming",
        "code.exe"
        | "cursor.exe"
        | "windsurf.exe"
        | "pycharm.exe"
        | "pycharm64.exe"
        | "idea.exe"
        | "idea64.exe"
        | "webstorm.exe"
        | "clion.exe"
        | "rider64.exe"
        | "devenv.exe"
        | "notepad++.exe"
        | "sublime_text.exe"
        | "atom.exe"
        | "vim.exe"
        | "nvim.exe"
        | "emacs.exe"
        | "windowsterminal.exe"
        | "powershell.exe"
        | "pwsh.exe"
        | "cmd.exe"
        | "wt.exe"
        | "conhost.exe" => return "coding",
        "discord.exe" | "wechat.exe" | "weixin.exe" | "qq.exe" | "telegram.exe" | "slack.exe"
        | "teams.exe" => return "chatting",
        "spotify.exe" | "music.ui.exe" | "vlc.exe" | "potplayermini64.exe" | "mpv.exe" => {
            return "media"
        }
        "winword.exe" | "excel.exe" | "powerpnt.exe" | "onenote.exe" | "notion.exe"
        | "obsidian.exe" | "typora.exe" => return "writing",
        _ => (),
    }
    let title = title.to_lowercase();
    if [
        "visual studio code",
        "cursor",
        "pycharm",
        "intellij",
        "webstorm",
        "github",
        "git",
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".rs",
        ".go",
        ".java",
        ".cpp",
        ".cs",
        ".json",
        "powershell",
        "terminal",
    ]
    .iter()
    .any(|&s| title.contains(s))
    {
        return "coding";
    }
    let media = [
        "youtube",
        "bilibili",
        "哔哩哔哩",
        "netflix",
        "spotify",
        "music",
    ]
    .iter()
    .any(|&s| title.contains(s));
    if matches!(
        process,
        "chrome.exe"
            | "msedge.exe"
            | "firefox.exe"
            | "brave.exe"
            | "opera.exe"
            | "vivaldi.exe"
            | "arc.exe"
            | "iexplore.exe"
    ) {
        return if media { "media" } else { "web" };
    }
    let word = |c: char| c.is_ascii_alphanumeric() || c == '_' || c == '-';
    if [
        "steam",
        "genshin",
        "原神",
        "崩坏",
        "star rail",
        "绝区零",
        "valorant",
        "league of legends",
        "minecraft",
        "osu!",
        "bang dream",
        "bandori",
    ]
    .iter()
    .any(|&key| {
        title.match_indices(key).any(|(offset, _)| {
            !title[..offset].chars().next_back().is_some_and(word)
                && !title[offset + key.len()..].chars().next().is_some_and(word)
        })
    }) {
        return "gaming";
    }
    if media {
        "media"
    } else if !process.is_empty() || !title.is_empty() {
        "desktop"
    } else {
        "unknown"
    }
}

#[derive(PartialEq, Eq)]
pub(crate) enum Evidence {
    #[cfg(windows)]
    ActiveDefaultDesktop,
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    LegacyUnverified,
}

pub(crate) fn safety() -> Result<Evidence, &'static str> {
    #[cfg(windows)]
    {
        windows::safety()
    }
    // Retain the historic macOS/Linux path guarded by platform capture
    // permissions. These systems have no equivalent verified WTS evidence.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    {
        Ok(Evidence::LegacyUnverified)
    }
    #[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
    {
        Err("safety_unsupported")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn titles_do_not_override_application_identity() {
        for (process, title, expected) in [
            ("settings_process.exe", "BandoriPet · 优化版体验", "desktop"),
            ("python.exe", "BandoriPet Settings", "desktop"),
            ("herdr.exe", "BANDORI-PET-REV", "desktop"),
            ("code.exe", "Bandori - workspace", "coding"),
            ("powershell.exe", "Bandori task", "coding"),
            ("chrome.exe", "Bandori wiki", "web"),
            ("firefox.exe", "BANDORI-PET-REV - GitHub", "coding"),
            ("winword.exe", "原神攻略", "writing"),
            ("discord.exe", "Genshin group", "chatting"),
            ("vlc.exe", "Bandori concert", "media"),
            ("bandoriclient.exe", "BanG Dream!", "gaming"),
            ("unknown.exe", "Genshin Impact", "gaming"),
        ] {
            assert_eq!(classify(process, title, 0), expected);
        }
        assert_eq!(classify("genshinimpact.exe", "Genshin Impact", 300), "idle");
        assert_eq!(classify("code.exe", "Bandori", 0), "coding");
        assert_eq!(classify("chrome.exe", "Bandori", 0), "web");
        assert_eq!(classify("chrome.exe", "Bilibili", 0), "media");
        assert_eq!(classify("", "bandori-pet", 0), "desktop");
        assert_eq!(classify("", "Latest: Bandori", 0), "gaming");
        assert_eq!(classify("steam.exe", "anything", 180), "idle");
    }
    #[test]
    fn window_metadata_allowlist() {
        let sample = State {
            category: "web",
            title: "private".into(),
            process: "browser.exe".into(),
            app: "Browser".into(),
        };
        assert_eq!(
            sample.permitted_metadata(&json!({"screen_awareness_include_process_name":false})),
            json!({})
        );
        assert_eq!(
            sample.permitted_metadata(&json!({})),
            json!({"process_name":"browser.exe","app_name":"Browser"})
        );
        assert_eq!(
            sample.permitted_metadata(&json!({"screen_awareness_include_process_name":false,
            "screen_awareness_include_window_title":true})),
            json!({"foreground_title":"private"})
        );
    }
}
