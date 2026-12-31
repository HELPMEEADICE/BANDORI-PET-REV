//! User-initiated, cancellable metadata check. Neither an arbitrary URL nor
//! executable content can be supplied by the IPC caller.
use crate::release::ReleaseTarget;
use reqwest::{redirect::Policy, Client, Url};
use serde_json::Value;
use std::time::Duration;

const LATEST: &str = "https://api.github.com/repos/HELPMEEADICE/BANDORI-PET-REV/releases/latest";
const RECENT: &str =
    "https://api.github.com/repos/HELPMEEADICE/BANDORI-PET-REV/releases?per_page=30";
const ASSET_PREFIX: &str = "/HELPMEEADICE/BANDORI-PET-REV/releases/download/";
const RELEASE_LIMIT: usize = 8 * 1024 * 1024;
const CHECKSUM_LIMIT: usize = 1024 * 1024;

fn trusted(url: &Url) -> bool {
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && matches!(
            url.host_str(),
            Some(
                "api.github.com"
                    | "github.com"
                    | "objects.githubusercontent.com"
                    | "release-assets.githubusercontent.com"
            )
        )
}

fn asset(url: &str) -> bool {
    Url::parse(url).is_ok_and(|u| {
        trusted(&u)
            && u.host_str() == Some("github.com")
            && u.path()
                .get(..ASSET_PREFIX.len())
                .is_some_and(|p| p.eq_ignore_ascii_case(ASSET_PREFIX))
    })
}

trait Fetch {
    async fn get(&self, url: &str, limit: usize) -> Result<Vec<u8>, String>;
}

impl Fetch for Client {
    async fn get(&self, url: &str, limit: usize) -> Result<Vec<u8>, String> {
        let mut res = self
            .get(url)
            .send()
            .await
            .map_err(|_| "Cannot reach release service")?;
        if !res.status().is_success() {
            return Err(format!("Release service HTTP {}", res.status().as_u16()));
        }
        if res.content_length().is_some_and(|n| n > limit as u64) {
            return Err("Release metadata exceeds size limit".into());
        }
        let mut data = vec![];
        while let Some(chunk) = res
            .chunk()
            .await
            .map_err(|_| "Release response interrupted")?
        {
            if data.len().saturating_add(chunk.len()) > limit {
                return Err("Release metadata exceeds size limit".into());
            }
            data.extend_from_slice(&chunk);
        }
        Ok(data)
    }
}

async fn resolve(source: &impl Fetch, target: ReleaseTarget<'_>) -> Result<Value, String> {
    let data = source.get(LATEST, RELEASE_LIMIT).await?;
    let latest: Value = serde_json::from_slice(&data).map_err(|_| "Invalid release metadata")?;
    if !latest.is_object() || latest["draft"] == true || latest["prerelease"] == true {
        return Err("Expected a published stable release".into());
    }
    let mut recent = Value::Null;
    let mut plan = target.plan(&latest, &recent, "");
    if plan.fetch_recent {
        if let Ok(data) = source.get(RECENT, RELEASE_LIMIT).await {
            recent = serde_json::from_slice(&data).unwrap_or(Value::Null);
            plan = target.plan(&latest, &recent, "");
        }
    }
    if let Some(url) = plan.info["download_url"].as_str().filter(|s| !s.is_empty()) {
        if !asset(url) {
            return Err("Unexpected release asset location".into());
        }
    }
    if let Some(url) = plan.checksum_url.as_deref().filter(|s| asset(s)) {
        if let Ok(data) = source.get(url, CHECKSUM_LIMIT).await {
            plan = target.plan(&latest, &recent, &String::from_utf8_lossy(&data));
        }
    }
    Ok(plan.info)
}

/// Read the native platform's release metadata only. The result is compatible
/// with the settings UpdateInfo fields. Drop the future to abort in-flight I/O.
pub async fn check(channel: &str, current_version: &str) -> Result<Value, String> {
    let platform = match (std::env::consts::OS, channel) {
        ("windows", "msi" | "inno" | "portable") => "win",
        ("linux", "linux_portable") => "linux",
        ("macos", "macos_app") => "mac",
        _ => return Err("Unsupported update channel for this platform".into()),
    };
    let arch = match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    };
    let client = Client::builder()
        .https_only(true)
        .connect_timeout(Duration::from_secs(8))
        .timeout(Duration::from_secs(20))
        .redirect(Policy::custom(|step| {
            if step.previous().len() < 5 && trusted(step.url()) {
                step.follow()
            } else {
                step.stop()
            }
        }))
        .user_agent(format!("BandoriPet/{current_version}"))
        .build()
        .map_err(|_| "Cannot initialize release transport")?;
    let target = ReleaseTarget {
        channel,
        platform,
        arch,
        current: current_version,
    };
    tokio::time::timeout(Duration::from_secs(45), resolve(&client, target))
        .await
        .map_err(|_| "Update check timed out")?
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::{collections::VecDeque, sync::Mutex};

    struct Offline(Mutex<VecDeque<(&'static str, Vec<u8>)>>);
    impl Fetch for Offline {
        async fn get(&self, url: &str, limit: usize) -> Result<Vec<u8>, String> {
            let (expected, data) = self
                .0
                .lock()
                .unwrap()
                .pop_front()
                .expect("unexpected request");
            assert_eq!(expected, url);
            if data.len() > limit {
                return Err("size".into());
            }
            Ok(data)
        }
    }
    const DIGEST: &str =
        "https://github.com/HELPMEEADICE/BANDORI-PET-REV/releases/download/v4/SHA256SUMS.txt";
    const ZIP: &str =
        "https://github.com/HELPMEEADICE/BANDORI-PET-REV/releases/download/v4/BandoriPet-win64.zip";
    fn target() -> ReleaseTarget<'static> {
        ReleaseTarget {
            channel: "portable",
            platform: "win",
            arch: "amd64",
            current: "3.3.0",
        }
    }
    fn release() -> Value {
        json!({"tag_name":"v4.1.0","assets":[
            {"name":"BandoriPet-win64.zip","browser_download_url":ZIP,"size":128},
            {"name":"SHA256SUMS.txt","browser_download_url":DIGEST}
        ]})
    }
    #[tokio::test]
    async fn fallback_release_uses_verified_digest_for_only_the_selected_architecture() {
        let files = format!(
            "{}  other.zip\n{} *BandoriPet-win64.zip\n",
            "a".repeat(64),
            "B".repeat(64)
        );
        let source = Offline(Mutex::new(VecDeque::from([
            (
                LATEST,
                json!({"tag_name":"v5","assets":[]})
                    .to_string()
                    .into_bytes(),
            ),
            (
                RECENT,
                json!([{"tag_name":"v4.2","draft":true,"assets":release()["assets"]},
                            {"tag_name":"v4.5","prerelease":true,"assets":release()["assets"]},
                            release()])
                .to_string()
                .into_bytes(),
            ),
            (DIGEST, files.into_bytes()),
        ])));
        let info = resolve(&source, target()).await.unwrap();
        assert_eq!(info["asset_sha256"], "b".repeat(64));
        assert_eq!(info["download_url"], ZIP);
        assert_eq!(info["latest_version"], "v4.1.0");
        assert_eq!(info["action"], "portable_zip");
        assert_eq!(info["can_update"], true);
        assert!(source.0.lock().unwrap().is_empty());
    }
    #[tokio::test]
    async fn untrusted_locations_oversized_manifests_and_empty_digests_fail_closed() {
        let mut broken = release();
        broken["assets"][0]["browser_download_url"] =
            json!("https://github.com/other/repo/releases/download/v4/x.zip");
        let source = Offline(Mutex::new(VecDeque::from([(
            LATEST,
            broken.to_string().into_bytes(),
        )])));
        assert!(resolve(&source, target()).await.is_err());
        for data in [b"unknown".to_vec(), vec![b'a'; CHECKSUM_LIMIT + 1]] {
            let source = Offline(Mutex::new(VecDeque::from([
                (LATEST, release().to_string().into_bytes()),
                (DIGEST, data),
            ])));
            let info = resolve(&source, target()).await.unwrap();
            assert_eq!(info["can_update"], false);
            assert_eq!(info["asset_sha256"], "");
        }
        assert!(check("source", "3.3.0").await.is_err());
    }
}
