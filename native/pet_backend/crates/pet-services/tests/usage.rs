//! An existing writer can legitimately outlive usage startup. It must not
//! force application exit to wait for the general ten-second SQL timeout.
use pet_db::Database;
use pet_services::Services;
use serde_json::json;
use std::{
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

fn contended() -> (tempfile::TempDir, Database, Services) {
    let dir = tempfile::tempdir().unwrap();
    let db = Database::open(&dir.path().join("data.db")).unwrap();
    db.with_connection(|c| {
        let timeout: u32 = c.query_row("PRAGMA busy_timeout", [], |row| row.get(0))?;
        assert_eq!(
            timeout, 10_000,
            "other database users keep the original wait"
        );
        c.execute_batch("BEGIN IMMEDIATE")?;
        Ok(())
    })
    .unwrap();
    let service =
        Services::start(dir.path().into(), dir.path().into(), json!({}), |_| true).unwrap();
    (dir, db, service)
}

fn release(db: &Database) {
    db.with_connection(|c| Ok(c.execute_batch("ROLLBACK")?))
        .unwrap();
}

fn counts(db: &Database) -> (i64, i64) {
    db.with_connection(|c| {
        Ok(c.query_row(
            "SELECT COUNT(*), COUNT(end_time) FROM usage_sessions",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?)
    })
    .unwrap()
}

#[test]
fn stop_while_another_writer_owns_the_database() {
    let (_dir, db, mut service) = contended();
    thread::sleep(Duration::from_millis(1600));
    let (done, finished) = mpsc::channel();
    let worker = thread::spawn(move || {
        service.shutdown();
        done.send(()).unwrap();
    });
    let started = Instant::now();
    let result = finished.recv_timeout(Duration::from_secs(3));
    let elapsed = started.elapsed();
    release(&db);
    worker.join().unwrap();
    assert!(
        result.is_ok(),
        "shutdown blocked by writer for at least {elapsed:?}"
    );
    assert_eq!(counts(&db), (0, 0));
    db.close().unwrap();
}

#[test]
fn a_short_write_conflict_still_creates_one_complete_usage_session() {
    let (_dir, db, mut service) = contended();
    thread::sleep(Duration::from_millis(2550));
    release(&db);
    let deadline = Instant::now() + Duration::from_secs(5);
    while counts(&db) == (0, 0) && Instant::now() < deadline {
        thread::sleep(Duration::from_millis(20));
    }
    assert_eq!(counts(&db), (1, 0));
    service.shutdown();
    assert_eq!(counts(&db), (1, 1));
    db.close().unwrap();
}
