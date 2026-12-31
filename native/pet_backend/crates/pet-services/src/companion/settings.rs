//! Private settings-pipe operations. Never expose the one-time pairing URI
//! in shared memory, logs, notifications, or general-purpose status replies.
use super::{auth, identity, Endpoint, Result};
use crate::context::{text, Context};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use serde_json::{json, Value};
use std::sync::Arc;
use tokio::sync::Semaphore;

#[cfg(test)]
mod tests;

const INVALID: &str = "invalid_request";
const STALE: &str = "conflict";
const TTL_MS: i64 = 120_000;

#[derive(Clone)]
pub struct CompanionSettings {
    ctx: Context,
    serial: Arc<Semaphore>,
}

impl CompanionSettings {
    pub(crate) fn new(ctx: Context) -> Self {
        Self {
            ctx,
            serial: Arc::new(Semaphore::new(1)),
        }
    }

    pub async fn issue_pairing(&self, params: Value) -> Result<Value> {
        self.issue(params, local_addresses).await
    }

    async fn issue(&self, params: Value, addresses: fn() -> Vec<String>) -> Result<Value> {
        let slot = self
            .serial
            .clone()
            .try_acquire_owned()
            .map_err(|_| "busy")?;
        let profile = params["profile_key"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or(INVALID)?;
        let port = params["port"]
            .as_u64()
            .filter(|p| (1024..=65535).contains(p))
            .ok_or(INVALID)?;
        if params.as_object().is_none_or(|m| m.len() != 2) {
            return Err(INVALID);
        }
        let valid = |cfg: &Value| {
            let active = text(&cfg["active_user_profile"]);
            let legacy = text(&cfg["user_name"]);
            // Settings also supports pre-profile installations. An empty
            // active key refers to their original name or the default user.
            let expected = match (active, legacy) {
                ("", "") => "__default__",
                ("", name) => name,
                (active, _) => active,
            };
            !self.ctx.stopped()
                && cfg["companion_enabled"] == true
                && u64::from(Endpoint::port(cfg)) == port
                && profile == expected
        };
        let (initial, profile_grant) = {
            let cfg = self.ctx.settings.borrow();
            (cfg.clone(), self.ctx.routes.profile.issue())
        };
        if !valid(&initial) {
            return Err(STALE);
        }
        let endpoint = match Endpoint::load(&self.ctx, &initial).await {
            Ok(endpoint) => endpoint,
            Err(_) => {
                // Enabling the service and opening the QR can race to assign
                // the first instance ID. Accept only an already committed ID.
                let latest = self.ctx.cfg();
                if !valid(&latest)
                    || !profile_grant.valid()
                    || uuid::Uuid::parse_str(text(&latest["companion_instance_id"])).is_err()
                {
                    return Err(STALE);
                }
                Endpoint::load(&self.ctx, &latest)
                    .await
                    .map_err(|_| STALE)?
            }
        };
        let (cfg, grant) = {
            let cfg = self.ctx.settings.borrow();
            (cfg.clone(), self.ctx.routes.pairing.issue())
        };
        if !valid(&cfg) || !profile_grant.valid() || !endpoint.matches(&cfg) {
            return Err(STALE);
        }
        let worker = self.ctx.clone();
        let receiver = endpoint.clone();
        let ticket = grant.clone();
        let (running, alive) = tokio::sync::oneshot::channel::<()>();
        // The blocking slot stays occupied until identity work completes,
        // even if the settings process exits and abandons this request.
        let (pin, hosts, _slot) = tokio::task::spawn_blocking(move || {
            if running.is_closed()
                || worker.stopped()
                || !ticket.valid()
                || !receiver.matches(&worker.cfg())
            {
                return Err(STALE);
            }
            let (_, pin) =
                identity::with_pin(&worker.data, &receiver).map_err(|_| "identity_unavailable")?;
            Ok((pin, addresses(), slot))
        })
        .await
        .map_err(|_| "unavailable")??;
        drop(alive);
        if !valid(&self.ctx.cfg()) || !grant.valid() {
            return Err(STALE);
        }
        let mut nonce = [0u8; 32];
        getrandom::fill(&mut nonce).map_err(|_| "unavailable")?;
        let token = URL_SAFE_NO_PAD.encode(nonce);
        let expires = chrono::Utc::now().timestamp_millis() + TTL_MS;
        let changes = json!({
            "companion_pairing_token_hash": auth::hash(&token),
            "companion_pairing_expires_at": expires,
            "companion_pairing_profile_key": profile,
        });
        if !self
            .ctx
            .patch_if(
                &cfg,
                changes,
                &[
                    "companion_enabled",
                    "companion_port",
                    "companion_instance_id",
                    "companion_device_name",
                    "active_user_profile",
                    "user_name",
                ],
                &grant,
            )
            .await
        {
            return Err(STALE);
        }
        let payload = json!({
            "v":1, "instanceId":endpoint.id, "name":endpoint.name,
            "hosts": hosts, "port":port, "pinSha256":pin,
            "token":token, "expiresAt":expires,
        });
        let data = URL_SAFE_NO_PAD.encode(payload.to_string());
        Ok(json!({"uri": format!("bandoripet://pair?data={data}"), "expiresAt":expires}))
    }

    pub async fn revoke(&self, params: Value) -> Result<Value> {
        let _guard = self.serial.try_acquire().map_err(|_| "busy")?;
        let id = params["device_id"]
            .as_str()
            .filter(|s| !s.is_empty() && s.len() <= 256)
            .ok_or(INVALID)?;
        if params.as_object().is_none_or(|m| m.len() != 1) {
            return Err(INVALID);
        }
        let (cfg, grant) = {
            let cfg = self.ctx.settings.borrow();
            (cfg.clone(), self.ctx.routes.companion.issue())
        };
        let Some(current) = cfg["companion_paired_devices"].as_array() else {
            return Ok(json!(false));
        };
        let remaining: Vec<_> = current.iter().filter(|d| d["id"] != id).collect();
        if remaining.len() == current.len() {
            return Ok(json!(false));
        }
        if !self
            .ctx
            .patch(&cfg, json!({"companion_paired_devices":remaining}), &grant)
            .await
        {
            return Err(STALE);
        }
        Ok(json!(true))
    }
}

fn local_addresses() -> Vec<String> {
    candidates(
        if_addrs::get_if_addrs()
            .unwrap_or_default()
            .iter()
            .map(|interface| interface.ip()),
    )
}

fn candidates(interfaces: impl IntoIterator<Item = std::net::IpAddr>) -> Vec<String> {
    let mut result = Vec::new();
    for ip in interfaces {
        if ip.is_loopback() || ip.is_unspecified() || ip.is_multicast() {
            continue;
        }
        let addr = ip.to_string();
        if !result.contains(&addr) {
            result.push(addr);
        }
        if result.len() == 16 {
            break;
        }
    }
    if result.is_empty() {
        result.push("127.0.0.1".into());
    }
    result
}
