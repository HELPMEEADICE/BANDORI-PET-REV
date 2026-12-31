//! One usage record per application session, independent of feature reloads.
//! Own one database and move it, never a lock guard, across blocking tasks.
use crate::context::Context;
use pet_db::{Database, Result};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    sync::oneshot,
    task::spawn_blocking,
    time::{sleep, Instant},
};

const START: Duration = Duration::from_millis(1300);
const HEARTBEAT: Duration = Duration::from_secs(300);
const LOCK_WAIT: Duration = Duration::from_millis(800);

trait Connection {
    fn call(&self, method: &str, args: &Value) -> Result<Value>;
    fn close(&self) -> Result<()>;
}
impl Connection for Database {
    fn call(&self, method: &str, args: &Value) -> Result<Value> {
        Database::call(self, method, args)
    }
    fn close(&self) -> Result<()> {
        Database::close(self)
    }
}

struct Session<D> {
    active: Option<(D, Value)>,
    closed: bool,
}
impl<D: Connection> Session<D> {
    fn new() -> Self {
        Self {
            active: None,
            closed: false,
        }
    }
    fn start(&mut self, open: impl FnOnce() -> Result<D>) -> Result<()> {
        if self.closed || self.active.is_some() {
            return Ok(());
        }
        let db = open()?;
        let id = match db.call("start_usage_session", &json!({})) {
            Ok(id) => id,
            Err(error) => {
                if db.close().is_err() {
                    tracing::warn!("usage database close after start failure failed");
                }
                return Err(error);
            }
        };
        self.active = Some((db, id));
        Ok(())
    }
    fn heartbeat(&self) -> Result<()> {
        if let Some((db, id)) = &self.active {
            db.call("heartbeat_usage_session", &json!({"session_id":id}))?;
        }
        Ok(())
    }
    fn close(&mut self) -> Result<()> {
        self.closed = true;
        if let Some((db, id)) = self.active.take() {
            let end = db.call("end_usage_session", &json!({"session_id":id}));
            let close = db.close();
            end?;
            close?;
        }
        Ok(())
    }
}

fn start(ctx: Context) -> Result<Session<Database>> {
    let mut session = Session::new();
    if !ctx.stopped() {
        session.start(|| {
            let db = Database::open_with_busy_timeout(&ctx.data.join("data.db"), LOCK_WAIT)?;
            if ctx.stopped() {
                db.close()?;
                return Err(pet_db::Error::Closed);
            }
            Ok(db)
        })?;
    }
    Ok(session)
}

pub(crate) async fn supervise(ctx: Context, mut stop: oneshot::Receiver<()>) {
    tokio::select! {
        biased;
        _=&mut stop=>return,
        _=sleep(START)=>(),
    }
    // The initial WAL and migration statements can also contend. Only retry
    // SQLite lock conflicts. A failed start has no committed usage row.
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut session = loop {
        let worker = ctx.clone();
        match spawn_blocking(move || start(worker)).await {
            Ok(Ok(session)) => break session,
            _ if ctx.stopped() => return,
            Ok(Err(pet_db::Error::Sql(error)))
                if Instant::now() < deadline
                    && matches!(
                        error.sqlite_error_code(),
                        Some(
                            pet_db::SqlErrorCode::DatabaseBusy
                                | pet_db::SqlErrorCode::DatabaseLocked
                        )
                    ) =>
            {
                tokio::select! {
                    biased;
                    _=&mut stop=>return,
                    _=sleep(Duration::from_millis(50))=>(),
                }
            }
            _ => {
                tracing::error!("usage database unavailable");
                return;
            }
        }
    };
    loop {
        tokio::select! {
            biased;
            _=&mut stop=>break,
            _=sleep(HEARTBEAT)=>(),
        }
        let task = spawn_blocking(move || {
            if session.heartbeat().is_err() {
                tracing::warn!("usage heartbeat failed");
            }
            session
        })
        .await;
        match task {
            Ok(updated) => session = updated,
            Err(_) => {
                tracing::error!("usage worker failed");
                return;
            }
        }
    }
    if !matches!(spawn_blocking(move || session.close()).await, Ok(Ok(()))) {
        tracing::error!("usage database close failed");
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::RefCell, rc::Rc};
    struct Mock {
        failure: &'static str,
        history: Rc<RefCell<Vec<String>>>,
    }
    impl Connection for Mock {
        fn call(&self, method: &str, args: &Value) -> Result<Value> {
            self.history.borrow_mut().push(method.to_owned());
            if method != "start_usage_session" {
                assert_eq!(args["session_id"], 15);
            }
            if method == self.failure {
                return Err(pet_db::Error::Closed);
            }
            Ok(json!(15))
        }
        fn close(&self) -> Result<()> {
            self.history.borrow_mut().push("close".into());
            Ok(())
        }
    }

    #[test]
    fn single_owner_failure_paths_and_no_restart_after_close() {
        for failure in [
            "",
            "start_usage_session",
            "heartbeat_usage_session",
            "end_usage_session",
            "early_exit",
        ] {
            let history = Rc::new(RefCell::new(vec![]));
            let open = || {
                Ok(Mock {
                    failure,
                    history: history.clone(),
                })
            };
            let mut session = Session::new();
            if failure == "early_exit" {
                session.close().unwrap();
                session.start(open).unwrap();
                assert!(history.borrow().is_empty());
                continue;
            }
            if failure == "start_usage_session" {
                assert!(session.start(open).is_err());
                session.close().unwrap();
                assert_eq!(*history.borrow(), ["start_usage_session", "close"]);
                continue;
            }
            session.start(open).unwrap();
            session.start(open).unwrap();
            assert_eq!(
                session.heartbeat().is_err(),
                failure == "heartbeat_usage_session"
            );
            assert_eq!(session.close().is_err(), failure == "end_usage_session");
            session.close().unwrap();
            session.start(open).unwrap();
            session.heartbeat().unwrap();
            assert_eq!(
                *history.borrow(),
                [
                    "start_usage_session",
                    "heartbeat_usage_session",
                    "end_usage_session",
                    "close"
                ]
            );
        }
    }
    #[tokio::test]
    async fn closing_before_timer_does_not_create_database() {
        let host = crate::test_support::Host::new(json!({}), json!({}));
        let (signal, stop) = oneshot::channel();
        signal.send(()).unwrap();
        supervise(host.ctx.clone(), stop).await;
        assert!(!host.ctx.data.join("data.db").exists());
    }
    #[tokio::test]
    async fn reload_does_not_start_a_second_session() {
        let host = crate::test_support::Host::new(json!({}), json!({}));
        let (signal, stop) = oneshot::channel();
        let task = tokio::spawn(supervise(host.ctx.clone(), stop));
        let path = host.ctx.data.join("data.db");
        tokio::time::timeout(Duration::from_secs(8), async {
            while !path.is_file() {
                sleep(Duration::from_millis(25)).await;
            }
        })
        .await
        .unwrap();
        host.settings
            .send_modify(|cfg| *cfg = std::sync::Arc::new(json!({"language":"ja"})));
        signal.send(()).unwrap();
        task.await.unwrap();
        let db = Database::open(&path).unwrap();
        let counts = db
            .with_connection(|c| {
                Ok(c.query_row(
                    "SELECT COUNT(*), COUNT(end_time) FROM usage_sessions",
                    [],
                    |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?)),
                )?)
            })
            .unwrap();
        assert_eq!(counts, (1, 1));
        db.close().unwrap();
    }
}
