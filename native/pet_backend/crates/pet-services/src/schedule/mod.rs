//! One scheduling owner, four bounded generation slots, one speech device.
//! On failure the session retains unsaved advances so due reminders are not
//! replayed every tick. A subsequent user edit supersedes the local advance.
pub(crate) mod calendar;
mod normalize;
mod notify;
mod plan;
pub(crate) use notify::same_route;

use crate::context::{text, Context};
use calendar::now;
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::{
    sync::mpsc,
    time::{sleep, Instant},
};

pub(crate) fn selected<'a>(cfg: &'a Value, explicit: &'a str) -> &'a str {
    let mut roles = cfg["models"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|v| text(&v["character"]))
        .filter(|name| !name.is_empty());
    let first = roles.next();
    if !explicit.is_empty()
        && (first.is_none() || first == Some(explicit) || roles.any(|s| s == explicit))
    {
        explicit
    } else {
        first.unwrap_or_else(|| text(&cfg["character"]))
    }
}

#[derive(Default)]
struct Deferred {
    expected: Value,
    changes: Value,
    warned: bool,
}
impl Deferred {
    fn project(&self, current: &Arc<Value>) -> Arc<Value> {
        let mut cfg = current.clone();
        if let Some(map) = self.changes.as_object() {
            for (key, value) in map {
                if current[key] == self.expected[key] && current[key] != *value {
                    Arc::make_mut(&mut cfg)[key] = value.clone();
                }
            }
        }
        cfg
    }
    fn update(&mut self, source: &Value, projected: &Value, changes: &mut Value) {
        // Retry an older failed save even if no additional alarm is due.
        if let Some(old) = self.changes.as_object() {
            for key in old.keys() {
                if source[key] != projected[key] && changes.get(key).is_none() {
                    changes[key] = projected[key].clone();
                }
            }
        }
        self.changes = changes.clone();
        self.expected = json!({});
        if let Some(map) = changes.as_object() {
            for key in map.keys() {
                self.expected[key] = source[key].clone();
            }
        }
    }
}

async fn schedule(mut ctx: Context, queue: mpsc::Sender<notify::Reminder>) {
    let mut pending = Deferred::default();
    let mut initial = true;
    sleep(Duration::from_millis(1200)).await;
    loop {
        let (before, permissions) = {
            let cfg = ctx.settings.borrow_and_update();
            (cfg.clone(), notify::Permissions::issue(&ctx.routes))
        };
        let cfg = pending.project(&before);
        let at = now();
        let mut plan = plan::make(&ctx, &cfg, at, initial);
        let deadline = Instant::now() + Duration::from_secs(50);
        initial = false;
        pending.update(&before, &cfg, &mut plan.updates);
        let changes = plan.updates.as_object().is_some_and(|v| !v.is_empty());
        if changes {
            let saved = ctx.patch(&before, plan.updates, &permissions.profile).await;
            if !permissions.profile.valid() {
                pending = Deferred::default();
                continue;
            }
            let current = ctx.cfg();
            if pending.changes.as_object().is_some_and(|map| {
                map.iter()
                    .any(|(k, v)| current[k] != *v && current[k] != before[k])
            }) {
                // A newer configuration won. Do not publish a stale alarm.
                pending = Deferred::default();
                continue;
            }
            if saved {
                pending.warned = false;
            } else if !pending.warned {
                pending.warned = true;
                tracing::error!("reminder state could not be saved");
                ctx.reliable("REMINDER_EVENT",&json!({
                    "source":"reminder","state":"error","mode":"replace_raw",
                    "title":ctx.tr("Reminder.save_failed_title","提醒状态保存失败"),
                    "text":ctx.tr("Reminder.save_failed_content","本次会话仍会继续运行，但重启后提醒可能恢复旧状态。请检查配置文件权限或占用。"),
                    "ttl_ms":12000,"anchor_to_pet":true
                }),&permissions.profile).await;
            }
        } else {
            pending.warned = false;
        }
        for message in plan.due {
            if queue
                .send(notify::Reminder {
                    message,
                    cfg: before.clone(),
                    permissions: permissions.clone(),
                    deadline,
                })
                .await
                .is_err()
            {
                return;
            }
        }
        // No periodic wakeup is needed when there are no timers. Active timers
        // still re-check civil time at least every 15s after an OS clock jump.
        let wake = plan
            .next
            .map(|next| (next - now()).num_milliseconds().clamp(100, 15000) as u64)
            .or_else(|| changes.then_some(15000));
        if let Some(delay) = wake {
            tokio::select! {
                _=sleep(Duration::from_millis(delay))=>(),
                update=ctx.settings.changed()=>if update.is_err(){return;},
            }
        } else if ctx.settings.changed().await.is_err() {
            return;
        }
    }
}

pub(crate) async fn supervise(ctx: Context) {
    let (tx, rx) = mpsc::channel(32);
    tokio::select! {
        _=schedule(ctx.clone(),tx)=>(),
        _=notify::run(&ctx,rx)=>(),
    }
}

#[cfg(test)]
mod lifecycle;
#[cfg(test)]
mod tests;
