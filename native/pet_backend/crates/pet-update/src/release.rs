//! Shared release selection for the runtime and the offline settings process.
//! Metadata processing is pure: a result cannot trigger any installation.
use serde_json::{json, Value};

const NO_CHECKSUM: &str = "Automatic update is disabled because this release does not provide a SHA-256 digest or checksum file for the selected asset.";

fn version(tag: &str) -> Option<[u64; 4]> {
    let mut numbers = [0; 4];
    let mut rest = &tag[tag.find(|c: char| c.is_ascii_digit())?..];
    for slot in &mut numbers {
        let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
        if digits == 0 {
            break;
        }
        *slot = rest[..digits].parse().ok()?;
        let Some(tail) = rest[digits..].strip_prefix('.') else {
            break;
        };
        rest = tail;
    }
    Some(numbers)
}

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}

fn tag(release: &Value) -> &str {
    let tag = string(&release["tag_name"]);
    if tag.is_empty() {
        string(&release["name"])
    } else {
        tag
    }
}

pub fn asset_action(name: &str, channel: &str) -> &'static str {
    let lower = name.to_ascii_lowercase();
    match channel {
        "msi" if lower.ends_with(".msi") => "install_msi",
        "inno" if lower.ends_with(".exe") => "install_inno",
        "portable" if lower.ends_with(".zip") || lower.ends_with(".7z") => "portable_zip",
        "macos_app" if lower.ends_with(".dmg") || lower.ends_with(".zip") => "install_macos",
        "linux_portable" if lower.ends_with(".zip") => "install_linux",
        _ => "",
    }
}

fn matches_arch(name: &str, tokens: &[&str]) -> &'static str {
    let contains = |names: &[&str]| names.iter().any(|token| tokens.contains(token));
    if contains(&["arm64", "aarch64", "winarm64"]) {
        "arm64"
    } else if contains(&["amd64", "x64", "win64", "winamd64"])
        || name.contains("x86_64")
        || name.contains("x86-64")
    {
        "amd64"
    } else if contains(&["x86", "i386", "i686", "win32"]) {
        "x86"
    } else {
        ""
    }
}

pub fn normalize_sha256(raw: &str) -> String {
    let lower = raw.trim().to_ascii_lowercase();
    let digest = lower.strip_prefix("sha256:").unwrap_or(&lower).trim();
    if digest.len() == 64 && digest.bytes().all(|c| c.is_ascii_hexdigit()) {
        digest.to_owned()
    } else {
        String::new()
    }
}

pub fn parse_checksum_file(content: &str, filename: &str) -> String {
    let basename = |name: &str| {
        name.rsplit(['/', '\\'])
            .next()
            .unwrap_or_default()
            .to_owned()
    };
    let target = basename(filename);
    let mut single = String::new();
    for line in content.lines().map(str::trim) {
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let (digest, listed) = line.split_once(char::is_whitespace).unwrap_or((line, ""));
        let digest = normalize_sha256(digest);
        if digest.is_empty() {
            continue;
        }
        let listed = listed.trim().trim_start_matches('*');
        if listed.is_empty() {
            single = digest;
        } else if basename(listed) == target {
            return digest;
        }
    }
    single
}

#[derive(Clone, Copy)]
pub struct ReleaseTarget<'a> {
    pub channel: &'a str,
    pub platform: &'a str,
    pub arch: &'a str,
    pub current: &'a str,
}

pub struct UpdatePlan {
    pub info: Value,
    pub fetch_recent: bool,
    pub checksum_url: Option<String>,
}

impl ReleaseTarget<'_> {
    fn matches(&self, name: &str) -> Option<bool> {
        let tokens = name
            .split(|c: char| !c.is_ascii_alphanumeric())
            .collect::<Vec<_>>();
        let mut identified = false;
        let mut matched = false;
        for token in &tokens {
            let platform = if token.starts_with("win") {
                "win"
            } else if token.starts_with("mac") || matches!(*token, "osx" | "darwin") {
                "mac"
            } else if token.starts_with("linux") {
                "linux"
            } else {
                continue;
            };
            identified = true;
            matched |= platform == self.platform;
        }
        let arch = matches_arch(name, &tokens);
        if (identified && !matched) || (!arch.is_empty() && arch != self.arch) {
            return None;
        }
        Some(!arch.is_empty())
    }

    fn score(&self, asset: &Value) -> Option<u8> {
        let name = string(&asset["name"]).to_ascii_lowercase();
        if string(&asset["browser_download_url"]).is_empty()
            || name.contains(['/', '\\', ':'])
            || name.chars().any(char::is_control)
            || asset_action(&name, self.channel).is_empty()
        {
            return None;
        }
        let mut score = if self.matches(&name)? { 3 } else { 0 };
        if name.contains("bandoripet") || name.contains("bandori-pet") {
            score += 8;
        }
        if name.contains(self.platform) || name.contains("win") {
            score += 4;
        }
        score += match self.channel {
            "portable" | "linux_portable" => 6,
            "inno" if name.contains("setup") || name.contains("installer") => 7,
            "inno" | "msi" => 5,
            "macos_app" if name.ends_with(".dmg") => 7,
            "macos_app" => 3,
            _ => 0,
        };
        Some(score)
    }

    pub fn select(&self, assets: &Value) -> Option<usize> {
        assets
            .as_array()?
            .iter()
            .enumerate()
            .rev()
            .filter_map(|(i, asset)| Some((i, self.score(asset)?)))
            .max_by_key(|(_, score)| *score)
            .map(|(i, _)| i)
    }

    fn checksum(&self, assets: &Value, name: &str) -> Option<String> {
        let file = name.to_ascii_lowercase();
        let sha = format!("{file}.sha256");
        let sum = format!("{file}.sha256sum");
        let mut manifest = None;
        for asset in assets.as_array()? {
            let url = string(&asset["browser_download_url"]);
            if url.is_empty() {
                continue;
            }
            let name = string(&asset["name"]).to_ascii_lowercase();
            if name == sha || name == sum {
                return Some(url.to_owned());
            }
            if matches!(
                name.as_str(),
                "sha256sums" | "sha256sums.txt" | "checksums.txt" | "checksum.txt"
            ) || (manifest.is_none()
                && name.starts_with("sha256sums-")
                && name.ends_with(".txt")
                && self.matches(&name).is_some())
            {
                manifest = Some(url.to_owned());
            }
        }
        manifest
    }

    /// The caller may fetch up to one recent-release list and one digest file.
    /// Missing or unreadable checksums always disable automatic installation.
    pub fn plan(&self, latest: &Value, recent: &Value, checksum: &str) -> UpdatePlan {
        let is_newer = |r: &Value| {
            version(tag(r))
                .zip(version(self.current))
                .is_some_and(|(release, current)| release > current)
        };
        let fetch_recent = is_newer(latest) && self.select(&latest["assets"]).is_none();
        let release = if fetch_recent {
            recent
                .as_array()
                .into_iter()
                .flatten()
                .filter(|r| r["draft"] != true && r["prerelease"] != true)
                .filter_map(|r| {
                    Some((
                        r,
                        version(string(&r["tag_name"]))?,
                        self.select(&r["assets"])?,
                    ))
                })
                .max_by_key(|(_, ver, _)| *ver)
                .map(|(r, _, _)| r)
                .unwrap_or(latest)
        } else {
            latest
        };
        let mut summary = string(&release["name"]);
        if summary.is_empty() {
            summary = tag(release);
        }
        let available = is_newer(release);
        let mut plan = UpdatePlan {
            info: json!({
                "channel":self.channel,"current_version":self.current,"latest_version": tag(release),
                "update_available":available,"can_update":false,"action":"",
                "summary":if summary.is_empty() { "Latest release" } else { summary },
                "detail": string(&release["body"]),"release_url":string(&release["html_url"]),
                "download_url":"","asset_name":"","asset_size":0,"asset_sha256":"",
                "commits_behind":0,"commits_ahead":0,
            }),
            fetch_recent: fetch_recent && recent.is_null(),
            checksum_url: None,
        };
        if !available {
            return plan;
        }
        let assets = &release["assets"];
        let Some(index) = self.select(assets) else {
            plan.info["detail"] = json!("A newer release exists, but no matching installer asset was found for this platform and architecture.");
            return plan;
        };
        let asset = &assets[index];
        let name = string(&asset["name"]);
        plan.info["asset_name"] = json!(name);
        plan.info["asset_size"] = json!(asset["size"].as_u64().unwrap_or_default());
        plan.info["download_url"] = json!(string(&asset["browser_download_url"]));
        plan.info["action"] = json!(asset_action(name, self.channel));
        let mut digest = normalize_sha256(string(&asset["digest"]));
        if digest.is_empty() {
            plan.checksum_url = self.checksum(assets, name);
            if plan.checksum_url.is_some() {
                digest = parse_checksum_file(checksum, name);
            }
        }
        if digest.is_empty() {
            let detail = string(&release["body"]);
            plan.info["detail"] = json!(if detail.is_empty() {
                NO_CHECKSUM.into()
            } else {
                format!("{detail}\n\n{NO_CHECKSUM}")
            });
        } else {
            plan.info["can_update"] = json!(true);
            plan.info["asset_sha256"] = json!(digest);
        }
        plan
    }
}
