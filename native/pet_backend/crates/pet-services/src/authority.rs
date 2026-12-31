//! A watch channel can collapse "off, then on" into a single unchanged
//! snapshot. Token generations advance synchronously under its write lock,
//! invalidating work that the reader has not yet seen or has already queued.
use serde_json::Value;
use std::sync::{
    atomic::{AtomicU64, Ordering},
    Arc,
};
use tokio::sync::watch;

/// One revocation domain for private, in-process work. Replacing its
/// generation never authorizes work issued before the replacement.
#[derive(Default)]
pub struct Authority(Arc<AtomicU64>);

/// A non-serializable check for the owner immediately before presentation.
/// It contains no settings, tokens or user data.
#[derive(Clone)]
pub struct Permit {
    source: Arc<AtomicU64>,
    issued: u64,
}

impl Permit {
    pub fn valid(&self) -> bool {
        self.source.load(Ordering::Acquire) == self.issued
    }
}

impl Authority {
    pub fn issue(&self) -> Permit {
        Permit {
            source: self.0.clone(),
            issued: self.current(),
        }
    }
    fn current(&self) -> u64 {
        self.0.load(Ordering::Acquire)
    }
    pub fn revoke(&self) {
        self.0.fetch_add(1, Ordering::AcqRel);
    }
}

#[derive(Default)]
pub(crate) struct Routes {
    pub screen: Authority,
    resumed: watch::Sender<u64>,
    pub outfit: Authority,
    pub speech: Authority,
    pub napcat: Authority,
    pub http_ai: Authority,
    pub http_chat: Authority,
    pub companion: Authority,
    pub pairing: Authority,
    pub mobile_profile: Authority,
    pub devices: crate::companion::ActiveDevices,
    pub retention: Authority,
    pub reminder: Authority,
    pub profile: Authority,
}

impl Routes {
    pub fn resume_signal(&self) -> watch::Receiver<u64> {
        self.resumed.subscribe()
    }

    pub fn resume(&self) {
        self.screen.revoke();
        self.resumed
            .send_modify(|generation| *generation = generation.wrapping_add(1));
    }

    pub fn reload(&self, settings: &watch::Sender<Arc<Value>>, cfg: Value) {
        settings.send_if_modified(|old| {
            if old.as_ref() == &cfg {
                return false;
            }
            let profile = pet_agent::user_key(old) != pet_agent::user_key(&cfg);
            if profile {
                self.profile.revoke();
            }
            if !crate::schedule::same_route(old, &cfg) {
                self.reminder.revoke();
            }
            if crate::attachments::policy(old) != crate::attachments::policy(&cfg) {
                self.retention.revoke();
            }
            if !crate::screen::same_route(old, &cfg) || profile {
                self.screen.revoke();
            }
            if !crate::outfit::same_route(old, &cfg) {
                self.outfit.revoke();
            }
            if !crate::voice::same_route(old, &cfg) || profile {
                self.speech.revoke();
            }
            if crate::napcat::changed(old, &cfg) {
                self.napcat.revoke();
            }
            for endpoint in [crate::http::Endpoint::Ai, crate::http::Endpoint::Chat] {
                if endpoint.changed(old, &cfg) {
                    endpoint.authority(self).revoke();
                }
            }
            let endpoint = [
                "companion_enabled",
                "companion_port",
                "companion_instance_id",
                "companion_device_name",
            ]
            .iter()
            .any(|&k| old[k] != cfg[k]);
            if endpoint {
                self.companion.revoke();
            }
            if endpoint
                || profile
                || [
                    "companion_pairing_token_hash",
                    "companion_pairing_profile_key",
                    "companion_pairing_expires_at",
                ]
                .iter()
                .any(|&k| old[k] != cfg[k])
            {
                self.pairing.revoke();
            }
            if endpoint || profile {
                self.mobile_profile.revoke();
            }
            if endpoint || old["companion_paired_devices"] != cfg["companion_paired_devices"] {
                self.devices.recheck(&cfg);
            }
            *old = Arc::new(cfg);
            true
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn rotating_one_http_token_preserves_unrelated_work() {
        let cfg = json!({"ai_status_port_enabled":true,"chat_integration_enabled":true,
            "ai_status_token":"test","chat_integration_token":"other"});
        let (settings, _rx) = watch::channel(Arc::new(cfg.clone()));
        let routes = Routes::default();
        let ai = routes.http_ai.issue();
        let other = [
            routes.screen.issue(),
            routes.outfit.issue(),
            routes.speech.issue(),
            routes.napcat.issue(),
            routes.http_chat.issue(),
        ];
        let mut rotated = cfg.clone();
        rotated["ai_status_token"] = json!("new");
        routes.reload(&settings, rotated);
        routes.reload(&settings, cfg);
        assert!(!ai.valid());
        assert!(other.iter().all(Permit::valid));
    }
}
