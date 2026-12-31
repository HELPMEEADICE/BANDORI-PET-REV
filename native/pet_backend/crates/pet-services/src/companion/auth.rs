use super::Result;
use crate::context::{text, Context};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, VecDeque},
    net::IpAddr,
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;
use tokio_tungstenite::tungstenite::http::HeaderMap;
use uuid::Uuid;

fn now() -> i64 {
    chrono::Utc::now().timestamp_millis()
}
pub(super) fn hash(token: &str) -> String {
    format!("{:x}", Sha256::digest(token.as_bytes()))
}
fn matches_hash(v: &Value, actual: &str) -> bool {
    let expected = v.as_str().unwrap_or_default().as_bytes();
    expected.len() == 64 && bool::from(expected.ct_eq(actual.as_bytes()))
}
fn profile(value: &Value) -> String {
    match text(value) {
        "" => "default",
        s => s,
    }
    .to_owned()
}
fn devices(cfg: &Value) -> impl Iterator<Item = &Value> {
    cfg["companion_paired_devices"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|v| v.is_object())
}

pub(super) struct Device {
    pub id: String,
    pub profile: String,
    digest: String,
    access: crate::Authority,
    pub permit: crate::Permit,
}

impl Device {
    pub fn revoke(&self) {
        self.access.revoke();
    }

    pub fn authorized(&self, cfg: &Value) -> bool {
        self.permit.valid()
            && cfg["companion_enabled"] == true
            && devices(cfg)
                .find(|dev| dev["id"] == self.id)
                .is_some_and(|row| {
                    profile(&row["profile_key"]) == self.profile
                        && matches_hash(&row["credential_hash"], &self.digest)
                })
    }
}

/// Only live logins are tracked. A credential removed and restored in rapid
/// succession cannot resume its old socket, while last_seen updates and
/// edits to another paired device leave the other sessions alone.
#[derive(Default)]
pub(crate) struct ActiveDevices(Mutex<Vec<Weak<Device>>>);

impl ActiveDevices {
    fn register(&self, device: &Arc<Device>) -> Option<()> {
        let mut active = self.0.lock().ok()?;
        active.retain(|entry| entry.strong_count() > 0);
        active.push(Arc::downgrade(device));
        Some(())
    }

    pub(crate) fn recheck(&self, cfg: &Value) {
        let mut active = self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        active.retain(|entry| {
            let Some(device) = entry.upgrade() else {
                return false;
            };
            if device.authorized(cfg) {
                return true;
            }
            device.revoke();
            false
        });
    }
}

pub(super) enum Login {
    Pair,
    Rejected,
    Credentials { id: String, digest: String },
}
impl Login {
    pub fn headers(headers: &HeaderMap) -> Self {
        let id = "x-bandori-device";
        let auth = "authorization";
        if !headers.contains_key(id) && !headers.contains_key(auth) {
            return Self::Pair;
        }
        if headers.get_all(auth).iter().count() != 1 || headers.get_all(id).iter().count() != 1 {
            return Self::Rejected;
        }
        let Some(id) = headers
            .get(id)
            .and_then(|v| v.to_str().ok())
            .filter(|s| !s.is_empty())
        else {
            return Self::Rejected;
        };
        let Some((scheme, token)) = headers
            .get(auth)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.split_once(' '))
        else {
            return Self::Rejected;
        };
        if !scheme.eq_ignore_ascii_case("bearer") || token.trim().is_empty() {
            return Self::Rejected;
        }
        Self::Credentials {
            id: id.to_owned(),
            digest: hash(token.trim()),
        }
    }

    pub async fn authenticate(self, ctx: &Context) -> Option<Arc<Device>> {
        let Self::Credentials { id, digest } = self else {
            return None;
        };
        let (cfg, client) = {
            // Keep the config read lock until registration. Reload takes
            // the locks in the same order and cannot miss this login.
            let cfg = ctx.settings.borrow();
            let row = devices(&cfg).find(|row| row["id"] == id)?;
            let access = crate::Authority::default();
            let client = Arc::new(Device {
                id,
                profile: profile(&row["profile_key"]),
                digest,
                permit: access.issue(),
                access,
            });
            if !client.authorized(&cfg) {
                return None;
            }
            ctx.routes.devices.register(&client)?;
            (cfg.clone(), client)
        };
        let mut rows = devices(&cfg).cloned().collect::<Vec<_>>();
        let device = rows.iter_mut().find(|row| row["id"] == client.id)?;
        device["last_seen_at"] = json!(now());
        // Only last_seen is best effort. A concurrent revocation always wins.
        let _ = ctx
            .patch(
                &cfg,
                json!({"companion_paired_devices":rows}),
                &client.permit,
            )
            .await;
        client.authorized(&ctx.cfg()).then_some(client)
    }
}

#[derive(Default)]
pub(super) struct Attempts(HashMap<IpAddr, VecDeque<Instant>>);
impl Attempts {
    pub fn allow(&mut self, ip: IpAddr) -> bool {
        let now = Instant::now();
        self.0.retain(|_, queue| {
            while queue
                .front()
                .is_some_and(|t| now.saturating_duration_since(*t) > Duration::from_secs(60))
            {
                queue.pop_front();
            }
            !queue.is_empty()
        });
        if self.0.len() >= 512 && !self.0.contains_key(&ip) {
            return false;
        }
        let attempts = self.0.entry(ip).or_default();
        if attempts.len() >= 5 {
            return false;
        }
        attempts.push_back(now);
        true
    }
}

/// One compare-and-swap covers the grant, profile binding and complete token
/// consumption. No long-lived device or bootstrap token is sent to the host.
pub(super) async fn pair(ctx: &Context, params: &Value) -> Result<Value> {
    let (cfg, permit) = {
        let cfg = ctx.settings.borrow();
        (cfg.clone(), ctx.routes.pairing.issue())
    };
    let ts = now();
    let token = params["token"].as_str().unwrap_or_default();
    if cfg["companion_enabled"] != true
        || token.is_empty()
        || cfg["companion_pairing_expires_at"].as_i64().unwrap_or(0) < ts
        || !matches_hash(&cfg["companion_pairing_token_hash"], &hash(token))
    {
        return Err("PAIRING_EXPIRED");
    }
    let id = Uuid::parse_str(text(&params["deviceId"]))
        .map_err(|_| "INVALID_DEVICE_ID")?
        .to_string();
    let credential = params["credential"].as_str().unwrap_or_default();
    if credential.chars().count() < 32 {
        return Err("WEAK_CREDENTIAL");
    }
    let name = match text(&params["deviceName"]) {
        "" => "Android",
        s => s,
    }
    .chars()
    .take(80)
    .collect::<String>();
    let profile = profile(&cfg["companion_pairing_profile_key"]);
    let mut rows = devices(&cfg)
        .filter(|row| row["id"] != id)
        .cloned()
        .collect::<Vec<_>>();
    rows.push(json!({
        "id":id,"name":name,"profile_key":profile,"credential_hash":hash(credential),
        "created_at":ts,"last_seen_at":ts,
    }));
    let changes = json!({"companion_paired_devices":rows,"companion_pairing_token_hash":"",
        "companion_pairing_expires_at":0,"companion_pairing_profile_key":profile,"companion_enabled":true});
    if !ctx.patch(&cfg, changes, &permit).await {
        return Err("PAIRING_EXPIRED");
    }
    Ok(json!({"deviceId":id,"profileKey":profile,"reconnect":true}))
}
