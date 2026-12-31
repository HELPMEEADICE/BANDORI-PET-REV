use super::*;
use crate::{
    test_support::{Host, Model},
    Event,
};
use tokio::time::timeout;

fn reminder(ctx: &Context) -> notify::Reminder {
    notify::Reminder {
        cfg: ctx.cfg(),
        deadline: Instant::now() + Duration::from_secs(8),
        message: json!({"kind":"alarm","description":"fixture reminder","character":"one"}),
    }
}

#[tokio::test]
async fn four_generations_refill_slots_and_profile_change_cancels_pending_models() {
    let model = Model::bind().await;
    let mut host = Host::new(
        json!({"llm_api_key":"fixture","llm_model_id":"demo","llm_api_url":model.url()}),
        Value::Null,
    );
    let (sender, queue) = mpsc::channel(8);
    let ctx = host.ctx.clone();
    let worker = tokio::spawn(async move { notify::run(&ctx, queue).await });
    for _ in 0..6 {
        sender.send(reminder(&host.ctx)).await.unwrap();
    }
    let mut pending = vec![];
    for _ in 0..4 {
        pending.push(model.request().await);
    }
    assert!(timeout(Duration::from_millis(75), model.0.accept())
        .await
        .is_err());
    pending.pop().unwrap().answer("[smile]first done").await;
    let Event::Broadcast(done) = host.event().await else {
        panic!("expected generated reminder");
    };
    assert!(done.starts_with("REMINDER_EVENT\t") && done.contains("first done"));
    pending.push(model.request().await);
    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["user_name"] = json!("other"));
    for item in pending {
        item.disconnected().await;
    }
    drop(sender);
    timeout(Duration::from_secs(2), worker)
        .await
        .unwrap()
        .unwrap();
    assert!(host.events.try_recv().is_err());
}

#[tokio::test]
async fn unavailable_audio_and_notification_cannot_stop_reminders_or_select_screen_route() {
    let mut host = Host::new(
        json!({"reminder_display_mode":"system",
        "screen_awareness_display_mode":"floating","tts_enabled":true}),
        Value::Null,
    );
    let (sender, queue) = mpsc::channel(2);
    let ctx = host.ctx.clone();
    let worker = tokio::spawn(async move { notify::run(&ctx, queue).await });
    sender.send(reminder(&host.ctx)).await.unwrap();
    let Event::Notify {
        title, text, reply, ..
    } = host.event().await
    else {
        panic!("wrong notification route");
    };
    assert_eq!(title, "one");
    assert!(text.contains("fixture reminder"));
    reply.send(false).unwrap();
    timeout(Duration::from_secs(2), async {
        while !host.ctx.voice.busy() {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["tts_enabled"] = json!(false));
    sender.send(reminder(&host.ctx)).await.unwrap();
    let Event::Notify { reply, .. } = host.event().await else {
        panic!("scheduler stopped after failed notification");
    };
    reply.send(true).unwrap();
    drop(sender);
    worker.await.unwrap();
}

#[tokio::test]
async fn failed_save_warns_once_and_does_not_repeat_a_due_alarm() {
    let mut host = Host::new(
        json!({"alarms":[{"time":"09:00","id":"a","next_at":"2020-01-01T09:00:00",
        "description":"once only"}]}),
        Value::Null,
    );
    let worker = tokio::spawn(supervise(host.ctx.clone()));
    let Event::Patch { reply, .. } = host.event().await else {
        panic!("save before notification");
    };
    reply.send(false).unwrap();
    for assertion in ["\"state\":\"error\"", "once only"] {
        let Event::Broadcast(event) = host.event().await else {
            panic!("notification missing");
        };
        assert!(event.contains(assertion));
    }
    for accept in [false, true] {
        host.settings
            .send_modify(|cfg| Arc::make_mut(cfg)["dark_theme"] = json!(!accept));
        let Event::Patch {
            expected,
            changes,
            reply,
        } = host.event().await
        else {
            panic!("expected a persistence retry");
        };
        if accept {
            assert!(host.patch(&expected, &changes));
        }
        reply.send(accept).unwrap();
        assert!(timeout(Duration::from_millis(90), host.events.recv())
            .await
            .is_err());
    }
    assert_eq!(host.ctx.cfg()["alarms"][0]["enabled"], false);
    worker.abort();
    assert!(worker.await.unwrap_err().is_cancelled());
    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["alarms"][0]["enabled"] = json!(true));
    assert!(host.events.try_recv().is_err());
}

#[test]
fn quiet_lifestyle_tick_reschedules_without_generation() {
    let host = Host::new(
        json!({
            "proactive_companion":{"enabled":true,"items":[{"id":"water","next_at":"2027-01-04T09:00:00"}]},
            "proactive_care_policy":{"enabled":true,"quiet_hours_enabled":true,"quiet_start":"08:00","quiet_end":"10:00"}
        }),
        Value::Null,
    );
    let at = calendar::parse(&json!("2027-01-04T09:01:27")).unwrap();
    let plan = plan::make(&host.ctx, &host.ctx.cfg(), at, false);
    assert!(plan.due.is_empty());
    assert_eq!(
        plan.updates["proactive_care_policy"]["last_skip_reason"],
        "quiet_hours"
    );
    assert!(plan.next.is_some_and(|next| next > at));
}
