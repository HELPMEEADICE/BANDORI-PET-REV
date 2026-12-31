use anyhow::{bail, ensure, Context, Result};
use pet_config::{
    package::{profile_merge_plan, SECRET_KEYS},
    AppConfigTransaction,
};
use serde_json::{json, Map, Value};
use std::{fs, path::PathBuf, time::SystemTime};

#[derive(Clone, Copy, PartialEq)]
enum Writer {
    Client,
    Import,
    Service,
    Placement,
}

pub struct Commit {
    pub delta: Value,
    pub accepted: Value,
    // Original keys only. Absence is distinct from an explicit null.
    pub rollback: Option<Map<String, Value>>,
}

pub struct Store {
    path: PathBuf,
    defaults: Value,
    pub value: Value,
    pub revision: u64,
    pub selection_changed: bool,
    stamp: Option<(SystemTime, u64)>,
}
fn timestamp(path: &std::path::Path) -> Option<(SystemTime, u64)> {
    let m = fs::metadata(path).ok()?;
    Some((m.modified().ok()?, m.len()))
}
/// serde_json promotes integer literals outside i64/u64 to f64 by default.
/// Reject those *before* any transaction, without changing feature flags in
/// every crate sharing serde_json. The JSON parser validates the grammar.
pub fn exact_integers(raw: &[u8]) -> bool {
    let mut pos = 0;
    while let Some(&byte) = raw.get(pos) {
        match byte {
            b'"' => {
                pos += 1;
                while let Some(&b) = raw.get(pos) {
                    pos += 1;
                    match b {
                        b'\\' => pos += 1,
                        b'"' => break,
                        _ => {}
                    }
                }
            }
            b'-' | b'0'..=b'9' => {
                let start = pos;
                while raw
                    .get(pos)
                    .is_some_and(|b| matches!(b, b'0'..=b'9' | b'-' | b'+' | b'.' | b'e' | b'E'))
                {
                    pos += 1;
                }
                let bytes = &raw[start..pos];
                if bytes.len() >= 19 && !bytes.iter().any(|b| matches!(b, b'e' | b'E' | b'.')) {
                    let Ok(text) = std::str::from_utf8(bytes) else {
                        return false;
                    };
                    if text.parse::<i64>().is_err() && text.parse::<u64>().is_err() {
                        return false;
                    }
                }
            }
            _ => pos += 1,
        }
    }
    true
}

fn document(tx: &AppConfigTransaction<'_>) -> Result<Value> {
    let Some(bytes) = tx.read_current(false)? else {
        return Ok(json!({}));
    };
    ensure!(exact_integers(&bytes), "configuration integer out of range");
    let doc: Value =
        serde_json::from_slice(&bytes).context("invalid config.json; original file preserved")?;
    ensure!(doc.is_object(), "config root must be an object");
    Ok(doc)
}
fn overlay(target: &mut Value, patch: Value) -> Result<()> {
    let Value::Object(o) = patch else {
        bail!("expected object")
    };
    target
        .as_object_mut()
        .context("expected config object")?
        .extend(o);
    Ok(())
}
fn sensitive(key: &str) -> bool {
    SECRET_KEYS.contains(&key)
        || matches!(
            key,
            "alarms"
                | "pomodoros"
                | "wayland_hyprland_global_pointer_allowed"
                | "companion_paired_devices"
                | "companion_llm_last_error"
                | "companion_tts_last_error"
                | "outfit_descriptions"
        )
        || [
            "token",
            "password",
            "secret",
            "api_key",
            "credentials",
            "pairing",
            "profiles",
            "prompt",
            "persona",
            "device_key",
            "mcp_servers",
        ]
        .iter()
        .any(|pattern| key.contains(pattern))
}
fn protected_value(key: &str, value: &Value) -> bool {
    sensitive(key)
        || match value {
            Value::Object(fields) => fields.iter().any(|(k, v)| protected_value(k, v)),
            Value::Array(entries) => entries.iter().any(|v| protected_value("", v)),
            Value::String(s) => key.ends_with("_url") && s.contains(['@', '?', '#']),
            _ => false,
        }
}
fn public_patch(patch: &Value) -> Value {
    if let Some(obj) = patch.as_object() {
        if obj.iter().any(|(k, v)| protected_value(k, v)) {
            return json!(obj.keys().collect::<Vec<_>>());
        }
    }
    let mut safe = patch.clone();
    if let Some(policy) = safe
        .get_mut("proactive_care_policy")
        .and_then(Value::as_object_mut)
    {
        for key in [
            "last_care_at",
            "last_screen_awareness_at",
            "last_skip_reason",
        ] {
            policy.remove(key);
        }
    }
    safe
}
fn normalize(key: &str, v: &mut Value, default: &Value) -> Result<()> {
    if key == "compact_ai_window_auto_hide_seconds" {
        let value = v
            .as_f64()
            .or_else(|| v.as_str()?.trim().parse::<i64>().ok().map(|n| n as f64));
        *v = json!((value.unwrap_or(8.) as i64).clamp(1, 600));
        return Ok(());
    }
    if key == "moc3_visible_height" {
        let height = v
            .as_f64()
            .or_else(|| v.as_str()?.trim().parse::<f64>().ok());
        *v = json!(height
            .filter(|n| n.is_finite())
            .unwrap_or(500.)
            .round_ties_even()
            .clamp(500., 800.) as i64);
        return Ok(());
    }
    if key == "dark_theme" && v.is_boolean() {
        return Ok(());
    }
    if matches!(
        key,
        "llm_enable_thinking"
            | "llm_aux_enable_thinking"
            | "revue_theme"
            | "wayland_hyprland_global_pointer_allowed"
    ) {
        ensure!(v.is_null() || v.is_boolean(), "invalid boolean");
    } else if default.is_number() {
        if let Some(text) = v.as_str() {
            *v = serde_json::from_str(text.trim()).context("invalid numeric setting")?
        }
        ensure!(v.is_number(), "expected number");
        if default.is_i64() && v.is_f64() {
            *v = json!(v.as_f64().context("invalid number")? as i64)
        }
    } else if !default.is_null() {
        ensure!(
            std::mem::discriminant(v) == std::mem::discriminant(default),
            "setting has wrong type"
        );
    }
    let range = match key {
        "ai_status_port" | "chat_integration_port" | "companion_port" => Some((1024, 65535)),
        _ => None,
    };
    if let Some((lo, hi)) = range {
        *v = json!(v.as_i64().context("invalid integer")?.clamp(lo, hi))
    }
    Ok(())
}
fn profiles(defaults: &Value, current: &Value, items: &mut Value) -> Result<()> {
    let builtins = &defaults["llm_api_profiles"];
    let mut incoming = Vec::new();
    for mut item in items.as_array().context("expected profiles")?.clone() {
        let name = item["name"]
            .as_str()
            .context("invalid profile name")?
            .trim()
            .to_string();
        if name.is_empty()
            || builtins
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v["name"] == name))
        {
            continue;
        }
        item["name"] = json!(name);
        let obj = item.as_object_mut().context("invalid profile")?;
        obj.retain(|k, _| !SECRET_KEYS.contains(&k.as_str()));
        for (k, v) in obj {
            normalize(k, v, &defaults[k])?
        }
        incoming.push(item);
    }
    let old = current.as_array().context("invalid local profiles")?;
    let names = |list: &[Value]| {
        list.iter()
            .map(|v| v["name"].as_str().unwrap_or_default().to_owned())
            .collect::<Vec<_>>()
    };
    let (keep, matches) = profile_merge_plan(&names(old), &names(&incoming));
    let mut merged: Vec<_> = keep.into_iter().map(|i| old[i].clone()).collect();
    for (mut item, index) in incoming.into_iter().zip(matches) {
        if let Some(i) = index {
            for &key in SECRET_KEYS {
                if let Some(secret) = old[i].get(key) {
                    item[key] = secret.clone()
                }
            }
        }
        merged.push(item)
    }
    *items = Value::Array(merged);
    Ok(())
}
fn model_identity(models: &Value) -> impl Iterator<Item = [&str; 3]> {
    models
        .as_array()
        .into_iter()
        .flatten()
        .filter(|m| m.is_object())
        .map(|m| ["character", "costume", "path"].map(|k| m[k].as_str().unwrap_or_default().trim()))
}
fn needs_relaunch(previous: &Value, current: &Value) -> bool {
    previous["vsync"] != current["vsync"]
        || model_identity(&previous["models"]).ne(model_identity(&current["models"]))
        || (["character", "costume"]
            .iter()
            .all(|k| current[k].as_str().is_some_and(|v| !v.trim().is_empty()))
            && (previous["character"] != current["character"]
                || previous["costume"] != current["costume"]))
}

impl Store {
    pub fn open(path: PathBuf) -> Result<Self> {
        let defaults: Value = serde_json::from_str(include_str!("../defaults.json"))?;
        let mut store = Self {
            path,
            value: defaults.clone(),
            defaults,
            revision: 0,
            selection_changed: false,
            stamp: None,
        };
        store.reload()?;
        Ok(store)
    }
    fn known(&self, key: &str) -> bool {
        self.defaults.get(key).is_some()
            || matches!(key, "pixel_window_width" | "pixel_window_height")
    }
    pub fn public_value(&self, key: &str) -> Result<&Value> {
        ensure!(
            self.known(key) && !protected_value(key, &self.value[key]),
            "protected setting"
        );
        Ok(&self.value[key])
    }
    pub fn public_delta(&self, patch: &Value) -> Value {
        if let Some(obj) = patch.as_object() {
            // Newer versions can add opaque fields to a shared config. Preserve
            // them on disk, but never copy unclassified values to public IPC.
            if obj.keys().any(|k| !self.known(k)) {
                return json!(obj.keys().collect::<Vec<_>>());
            }
        }
        public_patch(patch)
    }
    pub fn changed(&self) -> bool {
        timestamp(&self.path) != self.stamp
    }
    pub fn reload(&mut self) -> Result<Value> {
        let tx = if self.stamp.is_none() && self.revision == 0 {
            AppConfigTransaction::begin(&self.path)?
        } else {
            AppConfigTransaction::try_begin(&self.path)?
        };
        let mut next = self.defaults.clone();
        overlay(&mut next, document(&tx)?)?;
        pet_config::normalize::screen_settings(next.as_object_mut().context("invalid defaults")?);
        let stamp = timestamp(&self.path);
        drop(tx);
        self.adopt(next, stamp)
    }
    fn adopt(&mut self, next: Value, stamp: Option<(SystemTime, u64)>) -> Result<Value> {
        self.selection_changed = needs_relaunch(&self.value, &next);
        let mut changes: Map<_, _> = next
            .as_object()
            .context("invalid defaults")?
            .iter()
            .filter(|(k, v)| self.value.get(*k) != Some(*v))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        // Known fields revert to defaults. Extras have no default and must
        // also invalidate caches when another writer removes the field.
        if let Some(previous) = self.value.as_object() {
            for k in previous.keys().filter(|k| next.get(*k).is_none()) {
                changes.insert(k.clone(), Value::Null);
            }
        }
        self.stamp = stamp;
        if self.value != next {
            self.revision += 1;
            self.value = next
        }
        Ok(Value::Object(changes))
    }
    #[cfg(test)]
    fn patch(&mut self, patch: Value, expected: Option<&Value>, import: bool) -> Result<Value> {
        self.commit_patch(patch, expected, import).map(|c| c.delta)
    }

    // A settings receipt must describe all explicitly accepted fields, even
    // values already equal to the owner's cache. The delta may also include
    // a concurrent writer and is used for live component invalidation.
    pub fn commit_patch(
        &mut self,
        patch: Value,
        expected: Option<&Value>,
        import: bool,
    ) -> Result<Commit> {
        self.commit(
            patch,
            expected,
            if import {
                Writer::Import
            } else {
                Writer::Client
            },
        )
    }

    pub fn service_patch(&mut self, patch: Value, expected: &Value) -> Result<Value> {
        self.commit(patch, Some(expected), Writer::Service)
            .map(|c| c.delta)
    }

    fn commit(
        &mut self,
        mut patch: Value,
        expected: Option<&Value>,
        writer: Writer,
    ) -> Result<Commit> {
        let import = writer == Writer::Import;
        let tx = AppConfigTransaction::try_begin(&self.path)?;
        let mut disk = document(&tx)?;
        let mut latest = self.defaults.clone();
        overlay(&mut latest, disk.clone())?;
        pet_config::normalize::screen_settings(latest.as_object_mut().context("invalid defaults")?);
        if let Some(e) = expected {
            ensure!(
                e.as_object()
                    .context("expected object")?
                    .iter()
                    .all(|(k, v)| latest[k] == *v),
                "configuration conflict"
            );
        }
        let changes = patch.as_object_mut().context("expected patch")?;
        pet_config::normalize::screen_settings(changes);
        if import {
            let allowed: Vec<String> = serde_json::from_str(include_str!("../import_keys.json"))?;
            changes.retain(|k, _| allowed.contains(k) && !SECRET_KEYS.contains(&k.as_str()));
            ensure!(!changes.is_empty(), "empty import");
        }
        for (k, v) in changes.iter_mut() {
            ensure!(
                self.defaults.get(k).is_some()
                    || latest.get(k).is_some()
                    || matches!(k.as_str(), "pixel_window_width" | "pixel_window_height"),
                "unknown configuration field"
            );
            normalize(k, v, &self.defaults[k])?;
            if k == "models" {
                ensure!(
                    v.as_array()
                        .is_some_and(|a| a.iter().all(|m| m["character"].is_string())),
                    "invalid model selection"
                )
            }
            if import && k == "llm_api_profiles" {
                profiles(&self.defaults, &latest[k], v)?
            }
            if import
                && k == "llm_active_api_profile"
                && self.defaults["llm_api_profiles"]
                    .as_array()
                    .is_some_and(|a| a.iter().any(|p| p["name"] == *v))
            {
                *v = json!("")
            }
            if k == "proactive_care_policy" && writer != Writer::Service {
                let mut original = latest[k].clone();
                for key in [
                    "last_care_at",
                    "last_screen_awareness_at",
                    "last_skip_reason",
                ] {
                    v.as_object_mut().context("invalid policy")?.remove(key);
                }
                overlay(&mut original, v.take())?;
                *v = original;
            }
        }
        let rollback = (writer == Writer::Client
            && changes.iter().any(|(k, v)| {
                matches!(k.as_str(), "models" | "character" | "costume" | "vsync")
                    && disk.get(k) != Some(v)
            }))
        .then(|| {
            changes
                .keys()
                .filter_map(|k| disk.get(k).map(|v| (k.clone(), v.clone())))
                .collect()
        });
        overlay(&mut disk, patch.clone())?;
        let bytes = serde_json::to_vec_pretty(&disk)?;
        overlay(&mut latest, disk)?;
        pet_config::normalize::screen_settings(latest.as_object_mut().context("invalid defaults")?);
        let stamp = if writer == Writer::Placement {
            tx.try_commit_and_inspect(&bytes, timestamp)?
        } else {
            tx.commit_and_inspect(&bytes, timestamp)?
        };
        let delta = self.adopt(latest, stamp)?;
        Ok(Commit {
            delta,
            accepted: patch,
            rollback,
        })
    }

    /// An OS spawn can fail after writing the file the new renderer must
    /// read. Revert only this transaction, never a concurrent editor's work.
    pub fn rollback(&mut self, commit: &Commit) -> Result<Value> {
        let previous = commit.rollback.as_ref().context("no checkpoint")?;
        let tx = AppConfigTransaction::try_begin(&self.path)?;
        let mut disk = document(&tx)?;
        let fields = disk.as_object_mut().context("invalid config")?;
        let accepted = commit.accepted.as_object().context("expected patch")?;
        ensure!(
            accepted.iter().all(|(k, v)| fields.get(k) == Some(v)),
            "configuration conflict during rollback"
        );
        fields.retain(|k, _| !accepted.contains_key(k));
        fields.extend(previous.clone());
        let bytes = serde_json::to_vec_pretty(&disk)?;
        let mut next = self.defaults.clone();
        overlay(&mut next, disk)?;
        pet_config::normalize::screen_settings(next.as_object_mut().context("invalid defaults")?);
        let stamp = tx.commit_and_inspect(&bytes, timestamp)?;
        let restored = self.adopt(next, stamp)?;
        // The failed generation never took ownership. Still deliver unrelated
        // edits both before and after the initial commit.
        let mut changes = commit.delta.clone();
        overlay(&mut changes, restored)?;
        changes
            .as_object_mut()
            .context("invalid delta")?
            .retain(|k, _| !accepted.contains_key(k));
        self.selection_changed = changes.get("models").is_some()
            || changes.get("vsync").is_some()
            || changes.get("character").is_some()
            || changes.get("costume").is_some();
        Ok(changes)
    }

    pub fn placement(&mut self, character: &str, costume: &str, mut data: Value) -> Result<Value> {
        let mode = data
            .as_object_mut()
            .context("invalid placement")?
            .remove("pet_mode");
        let mut models = self.value["models"].clone();
        let entries = models.as_array_mut().context("invalid models")?;
        let mut patch = json!({});
        let multi = !entries.is_empty();
        let target = if multi {
            let Some(m) = entries
                .iter_mut()
                .find(|m| m["character"] == character && m["costume"] == costume)
            else {
                return Ok(json!({}));
            };
            m
        } else {
            if self.value["character"] != character || self.value["costume"] != costume {
                return Ok(json!({}));
            }
            &mut patch
        };
        let prefix = if mode.as_ref().unwrap_or(if multi {
            &target["pet_mode"]
        } else {
            &self.value["pet_mode"]
        }) == "pixel"
        {
            "pixel_window_"
        } else {
            "window_"
        };
        for k in ["x", "y", "width", "height"] {
            if let Some(v) = data.get(k).filter(|v| v.is_number()) {
                target[format!("{prefix}{k}")] = v.clone()
            }
        }
        target[format!("{prefix}placement")] = data;
        if multi {
            patch["models"] = models
        }
        let expected = if multi {
            json!({"models":self.value["models"]})
        } else {
            json!({"models":[],"character":character,"costume":costume})
        };
        let result = self.commit(patch, Some(&expected), Writer::Placement)?;
        let mut delta = result.delta;
        delta
            .as_object_mut()
            .context("invalid delta")?
            .retain(|k, _| result.accepted.get(k).is_none());
        Ok(delta)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn oversized_integer_literals_never_round_to_floats() {
        assert!(exact_integers(br#"{"nested":[-9223372036854775808,18446744073709551615,2.5e100],"s":"\"99999999999999999999999"}"#));
        assert!(!exact_integers(b"[-9223372036854775809]"));
        assert!(!exact_integers(
            br#"{"extra":[{"n":18446744073709551616}]}"#
        ));
    }

    #[test]
    fn concurrent_writer_cannot_stall_owner_or_lose_updates() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("config.json");
        let mut owner = Store::open(path.clone())?;
        let transaction = AppConfigTransaction::begin(&path)?;
        let start = std::time::Instant::now();
        let error = owner.patch(json!({"fps":72}), None, false).unwrap_err();
        assert!(error.to_string().contains("busy"));
        assert!(start.elapsed() < std::time::Duration::from_secs(1));
        transaction.commit(br#"{"show_fps":true}"#)?;
        owner.patch(json!({"fps":72}), None, false)?;
        assert_eq!(owner.value["show_fps"], true);
        assert_eq!(Store::open(path)?.value["fps"], 72);
        Ok(())
    }

    #[test]
    fn preserves_unknown_and_rejects_stale_updates() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("config.json");
        fs::write(&path, r#"{"fps":60,"future":42}"#)?;
        let mut cfg = Store::open(path.clone())?;
        cfg.patch(json!({"fps":90}), Some(&json!({"fps":60})), false)?;
        assert!(cfg
            .patch(json!({"fps":100}), Some(&json!({"fps":60})), false)
            .is_err());
        assert_eq!(Store::open(path)?.value["future"], 42);
        Ok(())
    }
    #[test]
    fn legacy_placement_uses_reported_mode_and_preserves_other_windows() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("config.json");
        fs::write(
            &path,
            r#"{"character":"arisa","costume":"casual","window_x":42,"models":[]}"#,
        )?;
        let mut cfg = Store::open(path.clone())?;
        cfg.placement(
            "arisa",
            "casual",
            json!({"pet_mode":"pixel","width":160,"height":240,"x":3,"y":5}),
        )?;
        let saved = Store::open(path)?;
        assert_eq!(saved.value["window_x"], 42);
        assert_eq!(saved.value["pixel_window_x"], 3);
        assert_eq!(saved.value["pixel_window_height"], 240);
        assert!(saved.value["pixel_window_placement"]
            .get("pet_mode")
            .is_none());
        Ok(())
    }
    #[test]
    fn rollback_keeps_unrelated_writes_and_never_overwrites_a_second_selection() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("config.json");
        fs::write(&path, br#"{"character":"anon","extra":null}"#)?;
        let mut owner = Store::open(path.clone())?;
        let patch = json!({"character":"rana","costume":"casual","fps":99});
        let pending = owner.commit_patch(patch.clone(), None, false)?;
        let mut editor = Store::open(path.clone())?;
        editor.patch(json!({"show_fps":true}), None, false)?;
        assert_eq!(owner.rollback(&pending)?, json!({"show_fps":true}));
        let disk: Value = serde_json::from_slice(&fs::read(&path)?)?;
        assert_eq!(
            disk,
            json!({"character":"anon","extra":null,"show_fps":true})
        );
        let next = owner.commit_patch(patch, None, false)?;
        editor.patch(json!({"costume":"different"}), None, false)?;
        assert!(owner.rollback(&next).is_err());
        assert_eq!(Store::open(path)?.value["costume"], "different");
        Ok(())
    }

    #[test]
    fn cas_preconditions_do_not_authorize_service_fields() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let mut owner = Store::open(dir.path().join("config.json"))?;
        let policy = json!({"last_care_at":"timestamp","last_skip_reason":"cooldown"});
        owner.service_patch(
            json!({"proactive_care_policy":policy}),
            &json!({"proactive_care_policy":{}}),
        )?;
        let delta = owner.patch(
            json!({"proactive_care_policy":{"last_care_at":"forged","global_cooldown_minutes":9}}),
            Some(&json!({"proactive_care_policy":policy})),
            false,
        )?;
        assert_eq!(delta["proactive_care_policy"]["last_care_at"], "timestamp");
        assert_eq!(
            owner.public_delta(&delta),
            json!({"proactive_care_policy":{"global_cooldown_minutes":9}})
        );
        Ok(())
    }

    #[test]
    fn unclassified_data_and_nested_credentials_only_invalidate() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("config.json");
        let mut owner = Store::open(path.clone())?;
        for patch in [
            json!({"future_feature":"opaque"}),
            json!({"models":[{"character":"name","api_key":"private"}]}),
            json!({"companion_paired_devices":[{"id":"device"}]}),
            json!({"tts_api_url":"http://localhost:1200?auth=private"}),
        ] {
            fs::write(&path, patch.to_string())?;
            let changes = owner.reload()?;
            let key = patch.as_object().unwrap().keys().next().unwrap();
            assert!(owner.public_value(key).is_err());
            let keys = owner.public_delta(&changes);
            assert!(keys.as_array().unwrap().iter().any(|v| v == key));
            if key == "models" {
                assert!(keys.as_array().unwrap().contains(&json!("future_feature")));
            }
        }
        Ok(())
    }

    #[test]
    fn public_updates_never_copy_credentials() {
        assert_eq!(
            public_patch(&json!({"llm_api_key":"fixture"})),
            json!(["llm_api_key"])
        );
    }
}
