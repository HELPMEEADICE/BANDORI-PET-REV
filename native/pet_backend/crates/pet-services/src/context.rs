use super::Event;
use pet_db::{Database, Error, Result};
use serde_json::{json, Value};
use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, OnceLock,
    },
    time::Duration,
};
use tokio::{
    sync::{oneshot, watch, OnceCell, Semaphore},
    task::spawn_blocking,
    time::timeout,
};

/// Call with symlink_metadata; Windows directory junctions also count as links.
pub(crate) fn regular(meta: &std::fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    !meta.is_symlink()
}

/// At most one transaction queued on the blocking pool for this connection.
/// A cancelled caller cannot transfer its permit until the SQL itself returns.
pub(crate) struct Store {
    path: PathBuf,
    database: OnceCell<Arc<Database>>,
    serial: Arc<Semaphore>,
    stopping: Arc<AtomicBool>,
}

impl Store {
    pub(crate) async fn database(&self) -> Result<Arc<Database>> {
        let db = self
            .database
            .get_or_try_init(|| async {
                let path = self.path.clone();
                let stopping = self.stopping.clone();
                spawn_blocking(move || {
                    if stopping.load(Ordering::Acquire) {
                        return Err(Error::Closed);
                    }
                    Database::open(&path).map(Arc::new)
                })
                .await
                .map_err(|_| Error::Closed)?
            })
            .await?;
        Ok(db.clone())
    }

    pub fn interrupt(&self) {
        self.serial.close();
        if let Some(db) = self.database.get() {
            db.interrupt();
        }
    }

    pub async fn with_if<T: Send + 'static>(
        &self,
        authorization: &crate::Permit,
        f: impl FnOnce(&Database) -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let permit = self
            .serial
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| Error::Closed)?;
        if !authorization.valid() {
            return Err(Error::Closed);
        }
        let authorization = authorization.clone();
        let db = self.database().await?;
        let stopping = self.stopping.clone();
        spawn_blocking(move || {
            let _permit = permit;
            if stopping.load(Ordering::Acquire) || !authorization.valid() {
                return Err(Error::Closed);
            }
            f(&db)
        })
        .await
        .map_err(|_| Error::Closed)?
    }

    #[cfg(test)]
    pub async fn call(&self, op: &'static str, args: Value) -> Result<Value> {
        self.database().await?.call(op, &args)
    }

    /// A blocking job queued behind another database user can start after
    /// its requester has been cancelled. Revalidate inside the worker.
    pub async fn call_if(
        &self,
        permit: &crate::Permit,
        op: &'static str,
        args: Value,
    ) -> Result<Value> {
        self.with_if(permit, move |db| db.call(op, &args)).await
    }
}

#[derive(Clone)]
pub(crate) struct Context {
    pub assets: Arc<PathBuf>,
    pub data: Arc<PathBuf>,
    pub settings: watch::Receiver<Arc<Value>>,
    pub facts: watch::Receiver<Arc<Value>>,
    pub store: Arc<Store>,
    pub lip_queue: Arc<OnceLock<PathBuf>>,
    pub routes: Arc<crate::authority::Routes>,
    stopping: Arc<AtomicBool>,
    send: Arc<dyn Fn(Event) -> bool + Send + Sync>,
    pub agent: pet_agent::Agent,
    pub voice: Arc<crate::voice::Voice>,
}

impl Context {
    pub fn new(
        data: PathBuf,
        assets: PathBuf,
        settings: watch::Receiver<Arc<Value>>,
        facts: watch::Receiver<Arc<Value>>,
        send: impl Fn(Event) -> bool + Send + Sync + 'static,
        stopping: Arc<AtomicBool>,
    ) -> Self {
        let store = Arc::new(Store {
            path: data.join("data.db"),
            database: OnceCell::new(),
            serial: Arc::new(Semaphore::new(1)),
            stopping: stopping.clone(),
        });
        Self {
            agent: pet_agent::Agent::new(assets.clone()),
            voice: Arc::default(),
            assets: Arc::new(assets),
            data: Arc::new(data),
            settings,
            facts,
            store,
            routes: Arc::default(),
            stopping,
            lip_queue: Arc::default(),
            send: Arc::new(send),
        }
    }

    pub fn cfg(&self) -> Arc<Value> {
        self.settings.borrow().clone()
    }

    pub fn stopped(&self) -> bool {
        self.stopping.load(Ordering::Acquire)
    }

    pub fn send(&self, event: Event) -> bool {
        !self.stopped() && (self.send)(event)
    }

    pub fn broadcast(&self, topic: &str, payload: &Value, permit: &crate::Permit) -> bool {
        permit.valid()
            && self.send(Event::Broadcast(
                format!("{topic}\t{payload}"),
                permit.clone(),
            ))
    }

    pub async fn reliable(&self, topic: &str, payload: &Value, permit: &crate::Permit) -> bool {
        for delay in [0, 40, 100, 250, 500] {
            if delay != 0 {
                tokio::time::sleep(Duration::from_millis(delay)).await;
            }
            if self.stopped() || !permit.valid() {
                return false;
            }
            if self.broadcast(topic, payload, permit) {
                return true;
            }
        }
        false
    }

    pub async fn notify(&self, title: String, text: String) -> bool {
        self.notify_if(title, text, None).await
    }

    pub async fn notify_if(
        &self,
        title: String,
        text: String,
        permit: Option<crate::Permit>,
    ) -> bool {
        let (reply, result) = oneshot::channel();
        self.send(Event::Notify {
            title,
            text,
            permit,
            reply,
        }) && matches!(timeout(Duration::from_secs(3), result).await, Ok(Ok(true)))
    }

    /// Compare just the keys touched by this operation. Changes to unrelated
    /// settings such as window geometry must never roll back a reminder.
    pub async fn patch(&self, before: &Value, changes: Value, permit: &crate::Permit) -> bool {
        self.patch_if(before, changes, &[], permit).await
    }

    /// Also compare authorization or identity fields that must stay current
    /// until the host acquires the interprocess configuration lock.
    pub async fn patch_if(
        &self,
        before: &Value,
        changes: Value,
        guards: &[&str],
        permit: &crate::Permit,
    ) -> bool {
        if !permit.valid() {
            return false;
        }
        let Some(fields) = changes.as_object() else {
            return false;
        };
        if fields.is_empty() {
            return true;
        }
        let mut expected = json!({});
        for key in fields.keys() {
            expected[key] = before[key].clone();
        }
        for &key in guards {
            expected[key] = before[key].clone();
        }
        let (reply, result) = oneshot::channel();
        self.send(Event::Patch {
            expected,
            changes,
            permit: permit.clone(),
            reply,
        }) && matches!(timeout(Duration::from_secs(4), result).await, Ok(Ok(true)))
    }

    pub fn tr(&self, key: &str, fallback: &str) -> String {
        pet_agent::translation(language(&self.cfg()["language"]), key)
            .unwrap_or(fallback)
            .to_owned()
    }

    pub fn display_name(&self, character: &str) -> String {
        if character.is_empty() {
            return "BandoriPet".to_owned();
        }
        self.agent
            .display_name(character)
            .unwrap_or_else(|| character.into())
    }
}

pub(crate) fn read_json(path: &Path) -> Result<Value> {
    let bytes = std::fs::read(path)?;
    serde_json::from_slice(bytes.strip_prefix(&[0xef, 0xbb, 0xbf]).unwrap_or(&bytes))
        .map_err(|_| Error::Invalid("invalid resource JSON".into()))
}

pub(crate) fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}

pub(crate) fn number(v: &Value, fallback: i64) -> i64 {
    v.as_i64()
        .or_else(|| text(v).parse().ok())
        .unwrap_or(fallback)
}

pub(crate) fn language(v: &Value) -> &'static str {
    let tag = text(v).replace('-', "_").to_ascii_lowercase();
    let mut tags = tag.split('_');
    match tags.next() {
        Some("de" | "deutsch") => "de_DE",
        Some("es" | "espanol") => "es_ES",
        Some("en") => "en_US",
        Some("fr" | "french") => "fr_FR",
        Some("pt") => "pt_PT",
        Some("ru" | "russian") => "ru_RU",
        Some("ja" | "jp" | "japanese") => "ja",
        Some("ko" | "kr" | "korean") => "ko",
        Some("tw") => "zh_TW",
        Some("zh" | "cn") if tags.any(|t| matches!(t, "tw" | "hk" | "mo" | "hant")) => "zh_TW",
        _ => "zh_CN",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{external, test_support::Host};

    #[tokio::test]
    async fn waiting_external_write_cannot_reopen_a_store_after_revocation() {
        let cfg = json!({"chat_integration_enabled":true,"chat_integration_token":"test"});
        let mut host = Host::new(cfg.clone(), Value::Null);
        let permit = host.ctx.routes.http_chat.issue();
        let guard = host.ctx.store.serial.acquire().await.unwrap();
        let op = external::store(&host.ctx, json!({"text":"synthetic"}), &permit);
        tokio::pin!(op);
        tokio::select! {
            biased;
            _ = &mut op => panic!("store semaphore bypassed"),
            _ = tokio::task::yield_now() => (),
        }
        let mut off = cfg.clone();
        off["chat_integration_enabled"] = json!(false);
        host.ctx.routes.reload(&host.settings, off);
        host.ctx.routes.reload(&host.settings, cfg);
        drop(guard);
        assert!(matches!(op.await, Err(Error::Closed)));
        assert!(!host.ctx.store.path.exists());
        assert!(host.events.try_recv().is_err());
    }
}
