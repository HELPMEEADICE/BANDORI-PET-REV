//! Explicitly opted-in retention of managed attachment copies. Never recurse
//! or use a path from a message to decide what to delete.
use crate::{
    context::{number, regular, Context},
    schedule::calendar::Clock,
};
use chrono::{DateTime, Local, NaiveDateTime, TimeDelta};
use serde_json::{json, Value};
use std::{fs, io, path::Path, time::Duration};
use tokio::{
    task::spawn_blocking,
    time::{sleep_until, Instant},
};

const FIRST: Duration = Duration::from_millis(2500);
const PERIOD: Duration = Duration::from_secs(6 * 60 * 60);
pub(crate) fn policy(cfg: &Value) -> Option<i64> {
    (cfg["chat_attachment_auto_cleanup_enabled"] == true)
        .then(|| number(&cfg["chat_attachment_retention_days"], 30).clamp(1, 3650))
}

fn stamp(name: &str) -> Option<Clock> {
    let stamp = name.get(..14)?;
    if !stamp.bytes().all(|b| b.is_ascii_digit())
        || name.as_bytes().get(14) != Some(&b'-')
        || !name.as_bytes().get(15).is_some_and(u8::is_ascii_hexdigit)
    {
        return None;
    }
    NaiveDateTime::parse_from_str(stamp, "%Y%m%d%H%M%S").ok()
}

fn uploaded(path: &Path, metadata: &fs::Metadata) -> io::Result<Clock> {
    if let Some(value) = path
        .file_name()
        .and_then(|name| name.to_str())
        .and_then(stamp)
    {
        return Ok(value);
    }
    // A copy may carry the old mtime of the original file. The legacy
    // fallback uses ctime (Windows creation time, Unix inode change time).
    let modified = DateTime::<Local>::from(metadata.modified()?).naive_local();
    #[cfg(unix)]
    let changed = {
        use std::os::unix::fs::MetadataExt;
        DateTime::from_timestamp(metadata.ctime(), metadata.ctime_nsec() as u32)
            .ok_or_else(|| io::Error::other("invalid timestamp"))?
            .with_timezone(&Local)
            .naive_local()
    };
    #[cfg(not(unix))]
    let changed = DateTime::<Local>::from(metadata.created()?).naive_local();
    Ok(modified.max(changed))
}

fn safe_root(root: &Path) -> io::Result<bool> {
    let meta = match root.symlink_metadata() {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e),
    };
    let base = root
        .parent()
        .ok_or_else(|| io::Error::other("missing attachment directory"))?;
    if !meta.is_dir()
        || !regular(&meta)
        || root.canonicalize()? != base.canonicalize()?.join("chat_attachments")
    {
        return Err(io::Error::other("untrusted attachment directory"));
    }
    Ok(true)
}

fn remove_old(root: &Path, cutoff: Clock, authorized: impl Fn() -> bool) -> io::Result<usize> {
    if !authorized() || !safe_root(root)? {
        return Ok(0);
    }
    let mut failed = 0;
    let mut removed = 0;
    for entry in root.read_dir()? {
        if !authorized() {
            break;
        }
        let entry = match entry {
            Ok(e) => e,
            Err(_) => {
                failed += 1;
                continue;
            }
        };
        let path = entry.path();
        let Ok(meta) = path.symlink_metadata() else {
            failed += 1;
            continue;
        };
        if !regular(&meta) || !meta.is_file() {
            continue;
        }
        let Ok(time) = uploaded(&path, &meta) else {
            failed += 1;
            continue;
        };
        if time >= cutoff {
            continue;
        }
        if !safe_root(root)? || !authorized() {
            break;
        }
        if fs::remove_file(&path).is_ok() {
            removed += 1;
        } else {
            failed += 1;
        }
    }
    if failed > 0 {
        tracing::warn!(failed, "some managed attachments could not be cleaned");
    }
    Ok(removed)
}

async fn clean(
    ctx: &Context,
    days: i64,
    now: Clock,
    permit: &crate::Permit,
) -> pet_db::Result<usize> {
    let owner = ctx.clone();
    let guard = permit.clone();
    let root = ctx.data.join("chat_attachments");
    let count = spawn_blocking(move || {
        remove_old(&root, now - TimeDelta::days(days), || {
            guard.valid() && !owner.stopped() && policy(&owner.cfg()) == Some(days)
        })
    })
    .await
    .map_err(|_| pet_db::Error::Closed)??;
    if permit.valid() && !ctx.stopped() && policy(&ctx.cfg()) == Some(days) {
        let owner = ctx.clone();
        let guard = permit.clone();
        ctx.store
            .with_if(permit, move |db| {
                let root = owner.data.join("chat_attachments");
                safe_root(&root)?;
                if guard.valid() && !owner.stopped() && policy(&owner.cfg()) == Some(days) {
                    db.call("sanitize_attachments", &json!({"attachment_dir":root}))?;
                }
                Ok(())
            })
            .await?;
    }
    Ok(count)
}

pub(crate) async fn supervise(ctx: Context) {
    let mut settings = ctx.settings.clone();
    let (mut current, mut permit) = {
        let cfg = settings.borrow_and_update();
        (policy(&cfg), ctx.routes.retention.issue())
    };
    let started = Instant::now();
    let mut next = started + FIRST;
    loop {
        tokio::select! {
            result=settings.changed()=>{
                if result.is_err(){return;}
                let cfg = settings.borrow_and_update();
                let latest=policy(&cfg);
                if current!=latest || !permit.valid(){
                    current=latest;
                    permit=ctx.routes.retention.issue();
                    next=Instant::now();
                }
            }
            _=sleep_until(next),if current.is_some()=>{
                if let Some(days)=current{
                    if clean(&ctx,days,Local::now().naive_local(),&permit).await.is_err() && permit.valid(){
                        tracing::warn!("chat attachment cleanup failed");
                    }
                }
                // Keep the six-hour timer anchored to application startup.
                let elapsed=started.elapsed().as_secs();
                next=started+Duration::from_secs((elapsed/PERIOD.as_secs()+1)*PERIOD.as_secs());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::Host;
    #[test]
    fn opt_in_limits_and_filename_timestamp() {
        assert_eq!(policy(&json!({})), None);
        assert_eq!(
            policy(&json!({"chat_attachment_auto_cleanup_enabled":"false"})),
            None
        );
        for (v, expected) in [(0, 1), (12, 12), (4000, 3650)] {
            assert_eq!(
                policy(
                    &json!({"chat_attachment_auto_cleanup_enabled":true,"chat_attachment_retention_days":v})
                ),
                Some(expected)
            );
        }
        assert!(stamp("20260229090000-abc.wav").is_none());
        assert!(stamp("20250101000000-test").is_none());
        assert_eq!(FIRST, Duration::from_millis(2500));
        assert_eq!(PERIOD, Duration::from_secs(21600));
    }
    #[tokio::test]
    async fn deletes_only_expired_managed_copies_then_sanitizes_their_references() {
        let host = Host::new(json!({}), json!({}));
        let root = host.ctx.data.join("chat_attachments");
        fs::create_dir(&root).unwrap();
        let before = root.join("20200101000000-cafe 旧.txt");
        let boundary = root.join("20200102000000-a.txt");
        let sub = root.join("20200101000000-aaa");
        let recent = root.join("old name.txt");
        fs::create_dir(&sub).unwrap();
        for path in [&before, &boundary, &recent, &sub.join("nested.txt")] {
            fs::write(path, b"fixture").unwrap();
        }
        let now = stamp("20200103000000-a").unwrap();
        assert_eq!(
            clean(&host.ctx, 1, now, &host.ctx.routes.retention.issue())
                .await
                .unwrap(),
            0
        );
        assert!(before.is_file());
        assert!(!host.ctx.data.join("data.db").exists());
        let db = &host.ctx.store;
        let id = db
            .call(
                "create_conversation",
                json!({"character":"one","title":"fixture"}),
            )
            .await
            .unwrap();
        let references = json!([{"type":"file","path":before},{"type":"file","path":boundary}]);
        db.call(
            "add_message",
            json!({"conversation_id":id,"role":"user","content":"fixture",
            "reasoning_content":"","attachments_json":references.to_string(),"tool_trace_json":""}),
        )
        .await
        .unwrap();
        host.settings.send_replace(std::sync::Arc::new(json!({
            "chat_attachment_auto_cleanup_enabled":true,"chat_attachment_retention_days":1})));
        let old = host.ctx.cfg();
        let stale = host.ctx.routes.retention.issue();
        host.ctx.routes.reload(
            &host.settings,
            json!({"chat_attachment_auto_cleanup_enabled":false}),
        );
        host.ctx.routes.reload(&host.settings, (*old).clone());
        assert_eq!(clean(&host.ctx, 1, now, &stale).await.unwrap(), 0);
        assert!(before.is_file());
        assert_eq!(
            clean(&host.ctx, 1, now, &host.ctx.routes.retention.issue())
                .await
                .unwrap(),
            1
        );
        assert!(!before.exists());
        assert!(boundary.is_file() && recent.is_file() && sub.join("nested.txt").is_file());
        let raw = host
            .ctx
            .store
            .with_if(&host.ctx.routes.retention.issue(), |db| {
                db.with_connection(|c| {
                    Ok(
                        c.query_row("SELECT attachments_json FROM messages", [], |row| {
                            row.get::<_, String>(0)
                        })?,
                    )
                })
            })
            .await
            .unwrap();
        let remaining: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(remaining.as_array().unwrap().len(), 1);
        assert_eq!(remaining[0]["path"], json!(boundary));
    }
    #[cfg(unix)]
    #[test]
    fn refuses_redirected_attachment_directory() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().unwrap();
        let files = dir.path().join("other");
        fs::create_dir(&files).unwrap();
        let target = files.join("20200101000000-a");
        fs::write(&target, b"fixture").unwrap();
        let link = dir.path().join("chat_attachments");
        symlink(&files, &link).unwrap();
        assert!(remove_old(&link, Local::now().naive_local(), || true).is_err());
        assert!(target.is_file());
    }
}
