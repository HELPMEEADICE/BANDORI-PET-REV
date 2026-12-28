use crate::install::{check_report, Prepared};
use crate::{install_record, invalid, rollback, Result, Transaction};
use pet_plugin_core::{can_enable, grant_subset, load_state, lock_state, save_state};
use serde_json::{json, Value};
use std::path::Path;

pub struct Store<'a> {
    pub state: &'a Path,
    pub packages: &'a Path,
}

fn persist(lock: std::fs::File, path: &Path, state: Value, mut tx: Transaction) -> Result<()> {
    if let Err(e) = save_state(path, state) {
        tx.abort()?;
        return Err(e.into());
    }
    drop(lock);
    tx.commit();
    Ok(())
}

impl Store<'_> {
    /// Install from the host's private preview. Never accept a client-supplied report.
    pub fn install(
        &self,
        staging: &Path,
        mut preview: Value,
        seal: &str,
        enable: Option<bool>,
        trust: bool,
        downgrade: bool,
    ) -> Result<Value> {
        let id = preview["manifest"]["id"]
            .as_str()
            .ok_or_else(|| invalid("Missing plugin id"))?
            .to_owned();
        let version = preview["manifest"]["version"]
            .as_str()
            .ok_or_else(|| invalid("Missing plugin version"))?
            .to_owned();
        let payload = Path::new(
            preview["staging_path"]
                .as_str()
                .ok_or_else(|| invalid("Missing staging directory"))?,
        )
        .join("payload");
        check_report(&preview)?;
        let prepared = Prepared::new(staging, self.packages, &payload, seal)?;
        let target = self.packages.join(&id).join(&version);
        let lock = lock_state(self.state)?;
        let mut state = load_state(self.state)?;
        if trust
            && matches!(
                preview["report"]["signature"]["status"].as_str(),
                Some("valid" | "valid_trusted" | "valid_untrusted")
            )
        {
            let sig = &mut preview["report"]["signature"];
            let key = sig["fingerprint"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(|| invalid("Publisher fingerprint is required"))?;
            state["trusted_publishers"][key] = json!({"publisher":sig["publisher"]});
            sig["status"] = json!("valid_trusted");
            sig["trusted"] = json!(true);
            sig["message"] = json!("Signature is valid and the publisher is trusted");
        }
        let item = install_record(
            state["plugins"][&id].clone(),
            &preview,
            &target,
            enable,
            downgrade,
        )?;
        state["plugins"][&id] = item.clone();
        let tx = prepared.publish(self.packages, &id, &version)?;
        persist(lock, self.state, state, tx)?;
        Ok(item)
    }

    pub fn uninstall(&self, data: &Path, id: &str, delete_data: bool) -> Result<()> {
        let lock = lock_state(self.state)?;
        let mut state = load_state(self.state)?;
        if !state["plugins"]
            .as_object_mut()
            .and_then(|p| p.shift_remove(id))
            .is_some_and(|v| v.is_object())
        {
            return Err(missing(id));
        }
        let tx = Transaction::uninstall(self.packages, data, id, delete_data)?;
        persist(lock, self.state, state, tx)
    }
}

fn missing(id: &str) -> crate::PackageError {
    invalid(format!("Plugin is not installed: {id}"))
}

pub enum Action {
    Enable(bool),
    Grant(Value),
    Rollback,
}

/// Perform one registry edit, preserving the grants of inactive versions.
pub fn edit_record(path: &Path, id: &str, action: Action) -> Result<Value> {
    let _lock = lock_state(path)?;
    let mut state = load_state(path)?;
    let item = state["plugins"]
        .get_mut(id)
        .filter(|i| i.is_object())
        .ok_or_else(|| missing(id))?;
    match action {
        Action::Rollback => *item = rollback(item.take())?,
        Action::Enable(enabled) => {
            if enabled && !can_enable(item) {
                return Err(invalid("Plugin security report blocks enabling it"));
            }
            item["enabled"] = json!(enabled);
            item["pending_restart"] = json!(item["execution"] == "native");
        }
        Action::Grant(grants) => {
            if !grants.is_object() {
                return Err(invalid("Granted permissions must be a JSON object"));
            }
            if item["execution"] != "native" && !grant_subset(&grants, &item["permissions"]) {
                return Err(invalid(
                    "Granted permissions cannot exceed the plugin manifest",
                ));
            }
            let active = item["active_version"]
                .as_str()
                .unwrap_or_default()
                .to_owned();
            if let Some(record) = item["versions"].get_mut(active).filter(|v| v.is_object()) {
                record["granted_permissions"] = grants.clone();
            }
            item["granted_permissions"] = grants;
        }
    }
    let result = item.clone();
    save_state(path, state)?;
    Ok(result)
}
