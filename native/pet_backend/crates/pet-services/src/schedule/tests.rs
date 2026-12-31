use super::*;
use std::sync::atomic::AtomicBool;
use tokio::sync::watch;

fn sandbox() -> (tempfile::TempDir, Context) {
    let dir = tempfile::tempdir().unwrap();
    let (_, config) = watch::channel(Arc::new(json!({"language":"zh_CN"})));
    let context = Context::new(
        dir.path().into(),
        dir.path().into(),
        config.clone(),
        config,
        |_| false,
        Arc::new(AtomicBool::new(false)),
    );
    (dir, context)
}

#[test]
fn simultaneous_alarms_are_batched_and_retired_once() {
    let (_dir, ctx) = sandbox();
    let at = calendar::parse(&json!("2027-01-04T09:01:27")).unwrap();
    let items: Vec<_> = (1..=40)
        .map(|i| json!({"id":format!("id{i}"),"time":"09:00","next_at":"2027-01-04T09:00:00"}))
        .collect();
    let mut cfg = json!({"alarms":items,"models":[{"character":"alpha"},{"character":"beta"}]});
    let first = plan::make(&ctx, &cfg, at, false);
    assert_eq!(first.due.len(), 32);
    assert_eq!(first.due[0]["character"], "alpha");
    cfg["alarms"] = first.updates["alarms"].clone();
    let second = plan::make(&ctx, &cfg, at, false);
    assert_eq!(second.due.len(), 8);
    cfg["alarms"] = second.updates["alarms"].clone();
    let final_plan = plan::make(&ctx, &cfg, at, false);
    assert_eq!(final_plan.updates, json!({}));
    assert!(final_plan.next.is_none() && final_plan.due.is_empty());
}

#[test]
fn recurring_alarm_and_full_final_break() {
    let (_dir, ctx) = sandbox();
    let at = calendar::parse(&json!("2027-01-04T09:01:27")).unwrap();
    let cfg = json!({
        "alarms":[{"time":"9点","repeat":"weekdays","next_at":"2027-01-04T09:00:00","role":"beta"}],
        "pomodoros":[{"id":"p","phase":"focus","completed_focus_count":3,"repeat_count":4,"next_at":"2027-01-04T09:00:01"}],
        "models":[{"character":"alpha"},{"character":"beta"}]
    });
    let first = plan::make(&ctx, &cfg, at, false);
    assert_eq!(first.due.len(), 2);
    assert_eq!(first.due[0]["character"], "beta");
    assert_eq!(first.updates["alarms"][0]["next_at"], "2027-01-05T09:00:00");
    assert_eq!(first.due[1]["is_final_break"], true);
    assert_eq!(first.updates["pomodoros"][0]["phase_duration_sec"], 900);
    assert_eq!(first.updates["pomodoros"][0]["phase"], "long_break");
    let second = plan::make(
        &ctx,
        &first.updates,
        at + chrono::Duration::minutes(15),
        false,
    );
    assert_eq!(second.due.len(), 1);
    assert_eq!(second.due[0]["kind"], "pomodoro_done");
    assert_eq!(second.updates["pomodoros"][0]["status"], "completed");
    assert_eq!(second.updates["pomodoros"][0]["phase_duration_sec"], 0);
    assert_eq!(second.updates["pomodoros"][0]["next_at"], "");
}

#[test]
fn startup_defers_lifestyle_only_and_suppresses_duplicate_ids() {
    let (_dir, ctx) = sandbox();
    let at = calendar::parse(&json!("2027-01-04T09:01:27")).unwrap();
    let cfg = json!({
        "alarms":[{"time":"9点","id":"one","next_at":"2027-01-04T09:00:00"},{"time":"09:20","id":"one"}],
        "proactive_companion":{"enabled":"yes","items":[{"id":"water","next_at":"2027-01-04T09:00:00"}]},
        "proactive_care_policy":{"enabled":false}
    });
    let first = plan::make(&ctx, &cfg, at, true);
    assert_eq!(first.due.len(), 1);
    assert_eq!(first.due[0]["kind"], "alarm");
    assert_eq!(first.updates["alarms"].as_array().unwrap().len(), 1);
    assert_eq!(
        first.updates["proactive_companion"]["items"][1]["next_at"],
        "2027-01-04T10:31:27"
    );
    let next = plan::make(&ctx, &cfg, at, false);
    assert_eq!(next.due[1]["proactive_kind"], "water");
    assert_eq!(
        next.updates["proactive_care_policy"]["last_care_at"],
        "2027-01-04T09:01:27"
    );
}

#[test]
fn storage_failure_does_not_retrigger_or_overwrite_new_edits() {
    let mut pending = Deferred::default();
    let source = Arc::new(json!({"alarms":[{"enabled":true}]}));
    let mut patch = json!({"alarms":[{"enabled":false}]});
    pending.update(&source, &source, &mut patch);
    assert_eq!(&*pending.project(&source), &patch);
    let edit = Arc::new(json!({"alarms":[{"enabled":true,"time":"12:00"}]}));
    assert_eq!(&pending.project(&edit), &edit);
}
