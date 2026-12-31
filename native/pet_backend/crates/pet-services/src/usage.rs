//! One usage record per application session, independent of feature reloads.
//! Own one database and move it, never a lock guard, across blocking tasks.
use crate::context::Context;
use pet_db::{Database, Result};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    sync::oneshot,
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

struct Session<D: Connection> {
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

impl<D: Connection> Drop for Session<D> {
    fn drop(&mut self) {
        // A failed thread creation or unexpected task cancellation still owns
        // the only database handle. An ordinary close has consumed it already.
        if self.active.is_some() && self.close().is_err() {
            tracing::error!("usage database close on drop failed");
        }
    }
}

/// Startup, the five-minute heartbeat, and finalization are serialized by
/// supervise. Keep their SQL independent of DNS or capture work occupying
/// every shared blocking slot. There is no idle worker between operations.
async fn database_job<T: Send + 'static>(
    work: impl FnOnce() -> T + Send + 'static,
) -> std::io::Result<T> {
    let (done, ready) = oneshot::channel();
    let thread = std::thread::Builder::new()
        .name("bandori-usage".into())
        .spawn(move || {
            let value = work();
            let _ = done.send(());
            value
        })?;
    // The channel also closes if the worker unwinds. Join only after SQL has
    // finished, so other service futures keep running while SQLite is busy.
    let _ = ready.await;
    thread
        .join()
        .map_err(|_| std::io::Error::other("usage worker failed"))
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
        match database_job(move || start(worker)).await {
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
        let task = database_job(move || {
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
    if !matches!(database_job(move || session.close()).await, Ok(Ok(()))) {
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
    fn unrelated_blocking_work_cannot_delay_usage_close() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .max_blocking_threads(4)
            .build()
            .unwrap();
        runtime.block_on(async {
            let host = crate::test_support::Host::new(json!({}), json!({}));
            let db = Database::open(&host.ctx.data.join("data.db")).unwrap();
            let (shutdown, stop) = oneshot::channel();
            let mut task = tokio::spawn(supervise(host.ctx.clone(), stop));
            tokio::time::timeout(Duration::from_secs(8), async {
                while counts(&db).0 == 0 {
                    sleep(Duration::from_millis(25)).await;
                }
            }).await.unwrap();
            // Simulate every shared slot waiting on an unrelated OS operation.
            // No real DNS, network, or hardware is involved.
            let mut occupied = Vec::new();
            for _ in 0..4 {
                let (ready, started) = oneshot::channel();
                let (release, wait) = std::sync::mpsc::channel();
                let job = tokio::task::spawn_blocking(move || {
                    ready.send(()).unwrap();
                    wait.recv_timeout(Duration::from_secs(8)).unwrap()
                });
                started.await.unwrap();
                occupied.push((release, job));
            }
            shutdown.send(()).unwrap();
            let started = Instant::now();
            let result = tokio::time::timeout(Duration::from_millis(1500), &mut task).await;
            let elapsed = started.elapsed();
            let rows = counts(&db);
            for (release, job) in occupied {
                release.send(()).unwrap();
                job.await.unwrap();
            }
            if result.is_err() {
                task.await.unwrap();
                panic!("closing blocked behind unrelated jobs for {elapsed:?}, session counts {rows:?}");
            }
            result.unwrap().unwrap();
            assert_eq!(rows, (1, 1));
            db.close().unwrap();
        });
    }
    #[test]
    fn dropping_the_last_usage_owner_finishes_the_record_once() {
        let history = Rc::new(RefCell::new(vec![]));
        let mut session = Session::new();
        session
            .start(|| {
                Ok(Mock {
                    failure: "",
                    history: history.clone(),
                })
            })
            .unwrap();
        drop(session);
        assert_eq!(
            *history.borrow(),
            ["start_usage_session", "end_usage_session", "close"]
        );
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
        assert_eq!(counts(&db), (1, 1));
        db.close().unwrap();
    }

    fn counts(db: &Database) -> (i64, i64) {
        db.with_connection(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*), COUNT(end_time) FROM usage_sessions",
                [],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?)),
            )?)
        })
        .unwrap()
    }
}
