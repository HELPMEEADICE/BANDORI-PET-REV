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
    pub(crate) fn current(&self) -> u64 {
        self.0.load(Ordering::Acquire)
    }
    pub fn revoke(&self) {
        self.0.fetch_add(1, Ordering::AcqRel);
    }
}

#[derive(Default)]
pub(crate) struct Routes {
    pub screen: Authority,
    pub outfit: Authority,
}

impl Routes {
    pub fn reload(&self, settings: &watch::Sender<Arc<Value>>, cfg: Value) {
        settings.send_if_modified(|old| {
            if old.as_ref() == &cfg {
                return false;
            }
            if !crate::screen::same_route(old, &cfg)
                || pet_agent::user_key(old) != pet_agent::user_key(&cfg)
            {
                self.screen.revoke();
            }
            if !crate::outfit::same_route(old, &cfg) {
                self.outfit.revoke();
            }
            *old = Arc::new(cfg);
            true
        });
    }
}
