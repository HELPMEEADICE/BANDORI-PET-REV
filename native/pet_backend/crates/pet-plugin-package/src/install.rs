use crate::{
    invalid,
    paths::{hashes, real_directory},
    safe_relative_name, Result,
};
use pep440_rs::Version;
use pet_plugin_core::valid_plugin_id;
use serde_json::{json, Value};
use std::{
    fs,
    path::{Path, PathBuf},
};

fn version(text: &str) -> Result<Version> {
    text.parse().map_err(|_| invalid("Invalid plugin version"))
}

fn plugin_parent(root: &Path, id: &str) -> Result<PathBuf> {
    real_directory(root)?;
    if !valid_plugin_id(id) || safe_relative_name(id)? != id {
        return Err(invalid("Invalid plugin id"));
    }
    Ok(root.join(id))
}

/// Reversible same-filesystem directory moves. Keep this guard until the host's
/// atomic plugins.json write returns. Dropping an unfinished guard undoes the moves.
#[derive(Default)]
pub struct Transaction {
    moves: Vec<(PathBuf, PathBuf)>,
    trash: Vec<PathBuf>,
    copy: Option<tempfile::TempDir>,
}

/// Private, verified directory on the package filesystem. No other installer
/// can publish through the original preview name while state is being locked.
pub(crate) struct Prepared {
    guard: Transaction,
    private: PathBuf,
    copy: Option<tempfile::TempDir>,
}

impl Prepared {
    pub fn new(staging: &Path, packages: &Path, payload: &Path, expected: &str) -> Result<Self> {
        real_directory(staging)?;
        real_directory(packages)?;
        real_directory(payload)?;
        let src = payload.canonicalize()?;
        let root = staging.canonicalize()?;
        if src.parent().and_then(Path::parent) != Some(root.as_path()) || !src.ends_with("payload")
        {
            return Err(invalid("Plugin staging directory is invalid"));
        }
        let temporary = tempfile::Builder::new()
            .prefix(".install-")
            .tempdir_in(packages)?;
        let private = temporary.path().join("verified");
        let mut guard = Transaction::default();
        let copy = match fs::rename(&src, &private) {
            Ok(()) => {
                guard.moves.push((src, private.clone()));
                guard.trash.push(temporary.keep());
                None
            }
            Err(e) if e.kind() == std::io::ErrorKind::CrossesDevices => {
                fs::create_dir(&private)?;
                crate::archive::copy_directory(&src, &private.canonicalize()?)?;
                Some(temporary)
            }
            Err(e) => return Err(e.into()),
        };
        if hashes(&private)?.1 != expected {
            return Err(invalid("Plugin staging content changed after preview"));
        }
        Ok(Self {
            guard,
            private,
            copy,
        })
    }

    pub fn publish(mut self, packages: &Path, id: &str, version_text: &str) -> Result<Transaction> {
        real_directory(&self.private)?;
        version(version_text)?;
        if safe_relative_name(version_text)? != version_text || version_text.contains('/') {
            return Err(invalid("Invalid version path"));
        }
        let parent = plugin_parent(packages, id)?;
        if !parent.try_exists()? {
            fs::create_dir(&parent)?;
        }
        real_directory(&parent)?;
        let target = parent.join(version_text);
        if target.try_exists()? || target.is_symlink() {
            return Err(invalid(format!(
                "Plugin version is already installed: {id} {version_text}"
            )));
        }

        fs::rename(&self.private, &target)?;
        self.guard.moves.push((self.private, target));
        self.guard.copy = self.copy;
        Ok(self.guard)
    }
}

impl Transaction {
    pub fn install(
        staging: &Path,
        packages: &Path,
        payload: &Path,
        expected_payload_sha256: &str,
        id: &str,
        version_text: &str,
    ) -> Result<Self> {
        Prepared::new(staging, packages, payload, expected_payload_sha256)?.publish(
            packages,
            id,
            version_text,
        )
    }

    fn quarantine(&mut self, root: &Path, id: &str) -> Result<()> {
        let source = plugin_parent(root, id)?;
        if !source.try_exists()? {
            return Ok(());
        }
        real_directory(&source)?;
        let temp = tempfile::Builder::new()
            .prefix(".uninstall-")
            .tempdir_in(root)?;
        let destination = temp.path().join("removed");
        fs::rename(&source, &destination)?;
        self.trash.push(temp.keep());
        self.moves.push((source, destination));
        Ok(())
    }

    pub fn uninstall(packages: &Path, data: &Path, id: &str, delete_data: bool) -> Result<Self> {
        let mut tx = Self::default();
        tx.quarantine(packages, id)?;
        if delete_data {
            tx.quarantine(data, id)?;
        }
        Ok(tx)
    }

    /// State is durable. A locked file may remain quarantined and is never reactivated.
    pub fn commit(&mut self) {
        self.moves.clear();
        self.copy.take();
        for path in self.trash.drain(..) {
            let _ = fs::remove_dir_all(path);
        }
    }

    /// On a Windows sharing violation preserve the quarantine for manual recovery.
    pub fn abort(&mut self) -> Result<()> {
        while let Some((original, moved)) = self.moves.last() {
            if original.try_exists()? {
                return Err(invalid("Rollback target is occupied"));
            }
            fs::rename(moved, original)?;
            self.moves.pop();
        }
        for path in self.trash.drain(..) {
            let _ = fs::remove_dir(path);
        }
        Ok(())
    }
}
impl Drop for Transaction {
    fn drop(&mut self) {
        let _ = self.abort();
    }
}

pub fn permission_changes(old: &Value, new: &Value) -> Value {
    if old == new {
        json!({})
    } else {
        json!({"previous":old,"requested":new})
    }
}

fn current(item: &Value) -> &str {
    item["active_version"].as_str().unwrap_or_default()
}

fn preserve_grants(item: &mut Value) {
    let active = current(item).to_owned();
    if !active.is_empty() && item["versions"][&active].is_object() {
        item["versions"][&active]["granted_permissions"] = item
            .get("granted_permissions")
            .cloned()
            .unwrap_or_else(|| json!({}));
    }
}

pub(crate) fn check_report(preview: &Value) -> Result<()> {
    let report = &preview["report"];
    if report["blocked"] != false
        || matches!(
            report["signature"]["status"].as_str(),
            Some("invalid" | "unavailable")
        )
        || report["findings"]
            .as_array()
            .is_some_and(|v| v.iter().any(|f| f["blocking"] == true))
    {
        return Err(invalid(
            "Plugin cannot be installed because its security report is blocking",
        ));
    }
    Ok(())
}

/// Pure single-record mutation. The caller writes this and optional publisher
/// trust in the same state transaction.
pub fn install_record(
    mut item: Value,
    preview: &Value,
    target: &Path,
    enable: Option<bool>,
    allow_downgrade: bool,
) -> Result<Value> {
    check_report(preview)?;
    let report = &preview["report"];
    let manifest = &preview["manifest"];
    let next = manifest["version"]
        .as_str()
        .ok_or_else(|| invalid("Missing plugin version"))?;
    let old = current(&item).to_owned();
    if !old.is_empty() && !allow_downgrade && version(next)? < version(&old)? {
        return Err(invalid("Plugin downgrade requires explicit confirmation"));
    }
    if !item.is_object() {
        item = json!({});
    }
    if !item["versions"].is_object() {
        item["versions"] = json!({});
    }
    preserve_grants(&mut item);
    let target = target
        .to_str()
        .ok_or_else(|| invalid("Invalid package target encoding"))?;
    item["versions"][next] = json!({"path":target,"package_sha256":report["package_sha256"],
        "manifest":manifest,"scan":report,"source":preview["source"],"granted_permissions":manifest["permissions"]});
    if old != next {
        item["previous_version"] = json!(old);
    }
    item["active_version"] = json!(next);
    item["enabled"] = json!(enable.unwrap_or_else(|| item["enabled"].as_bool().unwrap_or(false)));
    item["source"] = preview["source"].clone();
    apply_manifest(&mut item, manifest, &manifest["permissions"]);
    Ok(item)
}

fn apply_manifest(item: &mut Value, manifest: &Value, grants: &Value) {
    for key in ["language", "execution", "permissions"] {
        if let Some(value) = manifest.get(key) {
            item[key] = value.clone();
        }
    }
    item["granted_permissions"] = if grants.is_object() {
        grants.clone()
    } else {
        item["permissions"].clone()
    };
    item["pending_restart"] = json!(item["execution"] == "native");
}

pub fn rollback(mut item: Value) -> Result<Value> {
    let previous = item["previous_version"]
        .as_str()
        .unwrap_or_default()
        .to_owned();
    let active = current(&item).to_owned();
    if previous.is_empty() || !item["versions"][&previous]["manifest"].is_object() {
        return Err(invalid("No previous plugin version is available"));
    }
    preserve_grants(&mut item);
    let old = &item["versions"][&previous];
    let manifest = old["manifest"].clone();
    let grants = old["granted_permissions"].clone();
    item["previous_version"] = json!(active);
    item["active_version"] = json!(previous);
    apply_manifest(&mut item, &manifest, &grants);
    Ok(item)
}

pub fn list_installed(plugins: &Value) -> Value {
    let mut entries: Vec<_> = plugins
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, v)| v.is_object())
        .collect();
    entries.sort_by_key(|(k, _)| *k);
    Value::Array(
        entries
            .into_iter()
            .map(|(id, item)| {
                let mut result = item.clone();
                result["id"] = json!(id);
                result["active"] = item["versions"]
                    .get(current(item))
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                result
            })
            .collect(),
    )
}

pub fn update_descriptor(payload: &[u8], id: &str, current: &str) -> Result<Value> {
    if payload.len() > 256 << 10 {
        return Err(invalid("Plugin update descriptor exceeds 256 KiB"));
    }
    let data: Value =
        serde_json::from_slice(payload.strip_prefix(b"\xef\xbb\xbf").unwrap_or(payload))
            .map_err(|e| invalid(format!("Plugin update descriptor is invalid JSON: {e}")))?;
    if data["id"] != id {
        return Err(invalid("Plugin update descriptor id does not match"));
    }
    let text = |key: &str| data[key].as_str().unwrap_or_default().trim();
    let latest = text("version");
    let url = text("package_url");
    let hash = text("sha256").to_ascii_lowercase();
    if latest.is_empty()
        || url.is_empty()
        || hash.len() != 64
        || !hash.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return Err(invalid(
            "Plugin update descriptor is missing version, package_url or SHA-256",
        ));
    }
    Ok(
        json!({"id":id,"current_version":current,"latest_version":latest,
        "update_available":version(latest)?>version(current)?,"package_url":url,"sha256":hash}),
    )
}
