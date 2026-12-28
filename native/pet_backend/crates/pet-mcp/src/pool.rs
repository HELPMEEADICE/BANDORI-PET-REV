//! The caller owns a lease (Arc) while a request is using the client.
//! Stop and drain never await under the registry lock.
use crate::{Client, Config, Error, Result};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};
use tokio::task::JoinSet;

const MAX_CLIENTS: usize = 64;

#[derive(Default)]
struct Registry {
    shared: HashMap<Config, (Arc<Client>, Instant)>,
    private: Vec<Weak<Client>>,
}

#[derive(Default)]
pub struct Pool(Mutex<Registry>);

impl Pool {
    pub fn acquire(&self, config: Config, shared: bool) -> Result<Arc<Client>> {
        let mut registry = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let now = Instant::now();
        if shared {
            if let Some((client, used)) = registry.shared.get_mut(&config) {
                if client.alive() {
                    *used = now;
                    return Ok(client.clone());
                }
                registry.shared.remove(&config);
            }
        }
        registry
            .private
            .retain(|entry| entry.upgrade().is_some_and(|c| c.alive()));
        if registry.shared.len() + registry.private.len() >= MAX_CLIENTS {
            let oldest = registry
                .shared
                .iter()
                .filter(|(_, (client, _))| Arc::strong_count(client) == 1)
                .min_by_key(|(_, (_, used))| *used)
                .map(|(key, _)| key.clone())
                .ok_or(Error::Busy)?;
            registry.shared.remove(&oldest);
        }
        let client = Arc::new(Client::new(config.clone()));
        if shared {
            registry.shared.insert(config, (client.clone(), now));
        } else {
            registry.private.push(Arc::downgrade(&client));
        }
        Ok(client)
    }

    pub fn reap(&self, idle: Duration) {
        let mut registry = self.0.lock().unwrap_or_else(|e| e.into_inner());
        registry.shared.retain(|_, (c, used)| {
            Arc::strong_count(c) > 1 || (c.alive() && used.elapsed() < idle)
        });
        registry.private.retain(|c| c.strong_count() > 0);
    }

    pub async fn close_all(&self) {
        let registry = std::mem::take(&mut *self.0.lock().unwrap_or_else(|e| e.into_inner()));
        let mut closing = JoinSet::new();
        for c in registry
            .shared
            .into_values()
            .map(|(c, _)| c)
            .chain(registry.private.into_iter().filter_map(|w| w.upgrade()))
        {
            closing.spawn(async move { c.close().await });
        }
        closing.join_all().await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn leases_and_identity() {
        let pool = Pool::default();
        let first = pool.acquire(Config::default(), true).unwrap();
        for k in ["url", "command", "cwd", "authorization", "label"] {
            let cfg = serde_json::from_value(serde_json::json!({k:"other"})).unwrap();
            assert!(!Arc::ptr_eq(&first, &pool.acquire(cfg, true).unwrap()));
        }
        let mut cfg = Config {
            args: vec!["a b".into()],
            ..Config::default()
        };
        let a = pool.acquire(cfg.clone(), true).unwrap();
        cfg.args = vec!["a".into(), "b".into()];
        assert!(!Arc::ptr_eq(&a, &pool.acquire(cfg, true).unwrap()));
        pool.reap(Duration::ZERO);
        assert!(Arc::ptr_eq(
            &first,
            &pool.acquire(Config::default(), true).unwrap()
        ));
        let weak = Arc::downgrade(&first);
        drop(first);
        pool.reap(Duration::ZERO);
        assert!(weak.upgrade().is_none());
        let mut leases = vec![a];
        for _ in 1..MAX_CLIENTS {
            leases.push(pool.acquire(Config::default(), false).unwrap());
        }
        assert!(matches!(
            pool.acquire(Config::default(), false),
            Err(Error::Busy)
        ));
        pool.close_all().await;
        pool.close_all().await;
        assert!(leases.iter().all(|c| !c.alive()));
    }
}
