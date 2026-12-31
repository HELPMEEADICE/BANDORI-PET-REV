//! A service can reject the streaming protocol while accepting ordinary
//! requests. Remember only confirmed incompatibilities, with an expiry for
//! upgrades and a small process-local limit across settings previews.

use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    hash::{BuildHasher, RandomState},
    sync::{Mutex, OnceLock},
    time::{Duration, Instant},
};

const LIMIT: usize = 16;
const TTL: Duration = Duration::from_secs(300);

pub(super) fn configure(request: &mut Value, qwen: bool, stream: bool) {
    if qwen {
        request["stream"] = json!(stream);
    } else if stream {
        request["stream_mode"] = json!("normal");
        request["media_type"] = json!("ogg");
        request["stream_format"] = json!("framed");
        request["chunk_size"] = json!(8);
    } else {
        request["stream_mode"] = json!("close");
        request["media_type"] = json!("wav");
    }
}

#[derive(Default)]
struct Rejections(VecDeque<(u64, Instant)>);

impl Rejections {
    fn contains(&mut self, route: u64, now: Instant) -> bool {
        self.0
            .retain(|&(_, when)| now.saturating_duration_since(when) < TTL);
        self.0.iter().any(|&(key, _)| key == route)
    }
    fn insert(&mut self, route: u64, now: Instant) {
        self.0.retain(|&(key, _)| key != route);
        if self.0.len() == LIMIT {
            self.0.pop_front();
        }
        self.0.push_back((route, now));
    }
}

// All device threads are transient. A bounded process cache avoids retaining
// complete endpoint URLs in a long-lived store. No guard spans I/O or await.
static REJECTED: Mutex<Rejections> = Mutex::new(Rejections(VecDeque::new()));

pub(super) struct Route(u64);

impl Route {
    pub(super) fn new(url: &str, preset: &str) -> Self {
        static HASHER: OnceLock<RandomState> = OnceLock::new();
        Self(HASHER.get_or_init(RandomState::new).hash_one((url, preset)))
    }
    pub(super) fn available(&self) -> bool {
        !REJECTED
            .lock()
            .is_ok_and(|mut cache| cache.contains(self.0, Instant::now()))
    }
    pub(super) fn remember(&self) {
        if let Ok(mut cache) = REJECTED.lock() {
            cache.insert(self.0, Instant::now());
        }
    }
}

pub(super) fn incompatible(status: u16) -> bool {
    matches!(status, 400 | 404 | 405 | 406 | 415 | 422 | 501)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn caches_only_protocol_rejections_and_expires_them() {
        for status in [400, 404, 405, 406, 415, 422, 501] {
            assert!(incompatible(status));
        }
        for status in [0, 401, 403, 408, 429, 500, 502] {
            assert!(!incompatible(status));
        }
        let mut cache = Rejections::default();
        let now = Instant::now();
        for i in 0..2 * LIMIT {
            cache.insert(i as u64, now);
        }
        assert_eq!(cache.0.len(), LIMIT);
        assert!(!cache.contains(0, now));
        assert!(cache.contains(LIMIT as u64, now));
        assert!(!cache.contains(LIMIT as u64, now + TTL));
    }
}
