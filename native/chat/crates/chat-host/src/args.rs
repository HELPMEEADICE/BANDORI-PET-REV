use crate::Args;
use serde_json::Value;

impl Args {
    pub fn parse(args: impl IntoIterator<Item = String>) -> Result<Self, String> {
        let mut args = args.into_iter();
        let mut out = Self {
            pet: [100, 100, 1, 1],
            ..Self::default()
        };
        let mut mode = None;
        while let Some(key) = args.next() {
            let mut value = || {
                args.next()
                    .ok_or_else(|| format!("missing value for {key}"))
            };
            match key.as_str() {
                "--compact" | "--chat" => {
                    let compact = key == "--compact";
                    if mode.replace(compact).is_some_and(|old| old != compact) {
                        return Err("--chat and --compact are mutually exclusive".into());
                    }
                    out.compact = compact;
                }
                "--character" => out.character = value()?.trim().to_owned(),
                "--group-characters" => {
                    let group = serde_json::from_str::<Vec<Value>>(&value()?)
                        .map_err(|_| "invalid --group-characters")?;
                    for item in group {
                        if let Some(name) = item.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                            if !out.group_characters.iter().any(|c| c == name) {
                                out.group_characters.push(name.into());
                            }
                        }
                    }
                }
                "--start-private-chat" => out.start_private_chat = true,
                "--headless" => out.headless = true,
                "--stdio" => out.stdio = true,
                "--pet-x" | "--pet-y" | "--pet-w" | "--pet-h" => {
                    let index = match key.as_str() {
                        "--pet-x" => 0,
                        "--pet-y" => 1,
                        "--pet-w" => 2,
                        _ => 3,
                    };
                    out.pet[index] = value()?.parse().map_err(|_| format!("invalid {key}"))?;
                }
                "--assets-root" | "--base-dir" => out.base_dir = value()?.into(),
                "--root" | "--data-dir" => out.data_dir = value()?.into(),
                "--config" => out.config = value()?.into(),
                "--db" => out.db = value()?.into(),
                "--lock" => out.lock = Some(value()?.into()),
                "--parent-pid" => {
                    out.parent_pid = Some(
                        value()?
                            .parse::<u32>()
                            .ok()
                            .filter(|v| *v > 0 && *v <= i32::MAX as u32)
                            .ok_or("invalid --parent-pid")?,
                    )
                }
                "--inbound" => out.queues[0] = Some(value()?.into()),
                "--reliable-inbound" => out.queues[1] = Some(value()?.into()),
                "--broadcast" => out.queues[2] = Some(value()?.into()),
                "--control" => out.queues[3] = Some(value()?.into()),
                _ => out.extra.push(key),
            }
        }
        if out.base_dir.as_os_str().is_empty() {
            out.base_dir = std::env::current_dir().map_err(|e| e.to_string())?;
        }
        if out.data_dir.as_os_str().is_empty() {
            out.data_dir = out.base_dir.clone();
        }
        if out.config.as_os_str().is_empty() {
            out.config = out.data_dir.join("config.json");
        }
        if out.db.as_os_str().is_empty() {
            out.db = out.data_dir.join("data.db");
        }
        if !out.character.is_empty() && !out.group_characters.contains(&out.character) {
            out.group_characters.insert(0, out.character.clone());
        }
        match out.queues.iter().flatten().count() {
            0 | 4 => Ok(out),
            _ => Err("chat IPC needs all four queue paths".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn old_launcher_arguments_and_unicode() {
        let a = Args::parse(
            [
                "--headless",
                "--character",
                "雪",
                "--pet-x",
                "-88",
                "--group-characters",
                r#"[" a ","a",null,""]"#,
                "--root",
                "test",
                "--start-private-chat",
            ]
            .map(String::from),
        )
        .unwrap();
        assert_eq!(a.group_characters, ["雪", "a"]);
        assert_eq!(a.pet[0], -88);
        assert!(a.headless && a.start_private_chat);
        assert_eq!(a.db, std::path::Path::new("test").join("data.db"));
        assert!(Args::parse(["--chat", "--compact"].map(String::from)).is_err());
        assert!(Args::parse(["--control", "file"].map(String::from)).is_err());
        assert!(Args::parse(["--parent-pid", "-1"].map(String::from)).is_err());
    }
}
