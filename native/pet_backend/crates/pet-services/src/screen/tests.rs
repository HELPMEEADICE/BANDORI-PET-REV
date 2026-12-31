use super::*;
use crate::test_support::{Host, Model};
use tokio::task::JoinHandle;
mod authorization;
mod receipts;
mod transport;

const FIXTURE: Probe = Probe {
    clock: wake::Sample::current,
    state: crate::desktop::State::synthetic,
    safety: || Ok(()),
    capture: |width, check| {
        assert_eq!(width, 1920);
        check()?;
        Ok("data:image/png;base64,ZmFrZQ==".into())
    },
};

struct ManualTests(mpsc::Sender<Request>, Arc<crate::authority::Routes>);

impl ManualTests {
    async fn send(&self, operation: String) -> Result<()> {
        self.0
            .send(Request::new(operation, &self.1))
            .await
            .map_err(|_| "closed")
    }
}

fn setup(model: &Model, probe: Probe) -> (Host, ManualTests, watch::Sender<u64>, JoinHandle<()>) {
    let host = Host::new(
        json!({
            "screen_awareness_enabled":true,"screen_awareness_max_screenshot_width":9000,
            "llm_api_key":"local-fixture","llm_api_url":model.url(),"llm_model_id":"visual",
            "models":[{"character":"one"}]
        }),
        json!({"pets":[{"character":"one","visible":true,"instance":"id-1",
        "position":{"instance":"id-1","w":24,"h":36}}]}),
    );
    let (manual, requests) = mpsc::channel(1);
    let (resume, generation) = watch::channel(0);
    let mut supervisor = create(host.ctx.clone(), requests, generation, probe);
    let handle = tokio::spawn(async move {
        supervisor.run().await;
    });
    let manual = ManualTests(manual, host.ctx.routes.clone());
    (host, manual, resume, handle)
}

fn toggle_screen(host: &Host) {
    let old = host.ctx.cfg();
    let mut off = (*old).clone();
    off["screen_awareness_enabled"] = json!(false);
    host.ctx.routes.reload(&host.settings, off);
    host.ctx.routes.reload(&host.settings, (*old).clone());
}

async fn await_status(host: &mut Host, code: &str) -> Value {
    loop {
        match host.event().await {
            Event::ScreenStatus(s) => {
                if s["code"] == code {
                    return s;
                }
            }
            Event::Patch {
                permit,
                expected,
                changes,
                reply,
            } => {
                assert!(permit.valid() && host.patch(&expected, &changes));
                reply.send(true).unwrap();
            }
            _ => panic!("unexpected host operation awaiting {code}"),
        }
    }
}

#[test]
fn paid_interval_can_shorten_but_wall_jumps_do_not_erase_it() {
    let mut cfg = json!({"screen_awareness_enabled":true,"screen_awareness_interval_minutes":30});
    let clock = calendar_clock();
    let mut timing = Schedule::default();
    assert_eq!(
        timing.next(&cfg, clock, FIXTURE),
        Some(clock + TimeDelta::minutes(30))
    );
    cfg["dark_theme"] = json!(true);
    assert_eq!(
        timing.next(&cfg, clock + TimeDelta::minutes(1), FIXTURE),
        Some(clock + TimeDelta::minutes(30))
    );
    timing.paid = Some(Instant::now() - Duration::from_secs(6 * 60));
    let future = clock + TimeDelta::hours(8);
    let paid = timing.next(&cfg, future, FIXTURE).unwrap();
    assert!((1439..=1440).contains(&(paid - future).num_seconds()));
    cfg["screen_awareness_interval_minutes"] = json!(5);
    assert!(timing.next(&cfg, future, FIXTURE).unwrap() <= future);
    timing.retry = Some(future + TimeDelta::seconds(60));
    assert_eq!(
        timing.next(&cfg, future, FIXTURE),
        Some(future + TimeDelta::seconds(60))
    );
}

fn calendar_clock() -> Clock {
    crate::schedule::calendar::parse(&json!("2027-03-25T12:00:00")).unwrap()
}

#[test]
fn resume_hold_survives_another_wall_change_and_receiver_edits() {
    let clock = calendar_clock();
    let cfg = json!({"screen_awareness_enabled":true,"screen_awareness_interval_minutes":5});
    let mut timing = Schedule {
        paid: Some(Instant::now() - Duration::from_secs(600)),
        ..Schedule::default()
    };
    assert!(timing.next(&cfg, clock, FIXTURE).unwrap() <= clock);
    timing.recover();
    assert!(timing.next(&Value::Null, clock, FIXTURE).is_none());
    timing.retry = None;
    for wall in [
        clock,
        clock + TimeDelta::hours(3),
        clock - TimeDelta::hours(1),
    ] {
        let next = timing.next(&cfg, wall, FIXTURE).unwrap();
        assert!((59..=60).contains(&(next - wall).num_seconds()));
        assert_eq!(timing.wait(next, wall, 5), Duration::from_secs(30));
    }
    timing.recovery = Some(Instant::now() - Duration::from_secs(1));
    assert!(timing.next(&cfg, clock, FIXTURE).unwrap() <= clock);
}

#[tokio::test]
async fn timer_detects_a_missed_resume_without_tray_before_automatic_capture() {
    use std::sync::atomic::{AtomicU64, Ordering};
    static JUMP: AtomicU64 = AtomicU64::new(0);
    let mut host = Host::new(
        json!({"screen_awareness_enabled":true,"screen_awareness_interval_minutes":5,
           "models":[{"character":"one"}]}),
        json!({}),
    );
    let probe = Probe {
        clock: || wake::Sample::after_sleep(JUMP.load(Ordering::Acquire)),
        capture: |_, _| panic!("acquired immediately after resume"),
        ..FIXTURE
    };
    let (manual, requests) = mpsc::channel(1);
    let mut signal = host.ctx.routes.resume_signal();
    let old = host.ctx.routes.screen.issue();
    let mut supervisor = create(
        host.ctx.clone(),
        requests,
        host.ctx.routes.resume_signal(),
        probe,
    );
    supervisor.schedule.paid = Some(Instant::now() - Duration::from_secs(600));
    let task = tokio::spawn(async move { supervisor.run().await });
    let initial = await_status(&mut host, "waiting").await;
    assert!(crate::schedule::calendar::parse(&initial["next_at"]).unwrap() <= now());
    JUMP.store(3600, Ordering::Release);
    tokio::time::timeout(Duration::from_secs(4), signal.changed())
        .await
        .unwrap()
        .unwrap();
    assert!(!old.valid());
    let status = await_status(&mut host, "waiting").await;
    assert_eq!(status["request"], 0);
    assert!(
        crate::schedule::calendar::parse(&status["next_at"]).unwrap()
            >= now() + TimeDelta::seconds(57)
    );
    assert!(!host.ctx.data.join("data.db").exists());
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn missed_resume_during_layout_rejects_pixels_and_invalidates_manual_work() {
    use std::sync::atomic::{AtomicU64, Ordering};
    static JUMP: AtomicU64 = AtomicU64::new(0);
    let model = Model::bind().await;
    let probe = Probe {
        clock: || wake::Sample::after_sleep(JUMP.load(Ordering::Acquire)),
        capture: |_, guard| {
            JUMP.store(120, Ordering::Release);
            guard()?;
            panic!("access to pixels after suspension");
        },
        ..FIXTURE
    };
    let (mut host, manual, _resume, task) = setup(&model, probe);
    let old = host.ctx.routes.screen.issue();
    manual.send("stale".into()).await.unwrap();
    let cancelled = await_status(&mut host, "cancelled").await;
    assert_eq!(cancelled["operation"], "stale");
    assert!(!old.valid());
    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
    assert!(
        tokio::time::timeout(Duration::from_millis(70), model.0.accept())
            .await
            .is_err()
    );
    drop(manual);
    task.await.unwrap();
}

#[test]
fn scene_multiplier_can_relax_before_the_previous_scene_deadline() {
    let clock = calendar_clock();
    let cfg = json!({"screen_awareness_enabled":true,"proactive_care_policy":{"last_care_at":stamp(clock),
        "global_cooldown_minutes":30,"state_rules":{"coding":{"cooldown_multiplier":2.0}}}});
    let at = clock + TimeDelta::minutes(30);
    let coding = Probe {
        state: || {
            let mut state = crate::desktop::State::synthetic();
            state.category = "coding";
            state
        },
        ..FIXTURE
    };
    let mut timing = Schedule {
        enabled: Some(clock),
        ..Schedule::default()
    };
    let next = timing.next(&cfg, at, coding).unwrap();
    assert_eq!(next, clock + TimeDelta::minutes(60));
    assert_eq!(timing.wait(next, at, 30), Duration::from_secs(2));
    assert_eq!(timing.next(&cfg, at, FIXTURE), Some(at));
}

#[test]
fn disabling_does_not_erase_time_paid_for_last_dispatch() {
    let cfg = json!({"screen_awareness_enabled":true,"screen_awareness_interval_minutes":10});
    let wall = now();
    let mut policy = Schedule {
        paid: Some(Instant::now() - Duration::from_secs(60)),
        ..Schedule::default()
    };
    assert!(policy.next(&Value::Null, wall, FIXTURE).is_none());
    let future = wall + TimeDelta::hours(2);
    let next = policy.next(&cfg, future, FIXTURE).unwrap();
    assert!((539..=540).contains(&(next - future).num_seconds()));
}

#[tokio::test]
async fn locked_or_hidden_desktop_never_captures_or_opens_db() {
    let model = Model::bind().await;
    let locked = Probe {
        safety: || Err("safety_unsafe"),
        capture: |_, _| panic!("denied capture"),
        ..FIXTURE
    };
    let (mut host, manual, _resume, task) = setup(&model, locked);
    manual.send("probe".into()).await.unwrap();
    assert_eq!(await_status(&mut host, "safety_unsafe").await["request"], 1);
    host.facts
        .send_modify(|facts| Arc::make_mut(facts)["pets"][0]["visible"] = json!(false));
    manual.send("probe".into()).await.unwrap();
    assert_eq!(await_status(&mut host, "target").await["request"], 2);
    assert!(!host.ctx.data.join("data.db").exists());
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn resume_drops_pending_request_and_does_not_present() {
    let model = Model::bind().await;
    let (mut host, manual, resume, task) = setup(&model, FIXTURE);
    manual.send("probe".into()).await.unwrap();
    let req = model.request().await;
    assert!(!req.data.contains("private title"));
    assert!(req.data.contains("sample.exe"));
    manual.send("second".into()).await.unwrap();
    assert_eq!(
        await_status(&mut host, "processing").await["operation"],
        "second"
    );
    resume.send(1).unwrap();
    assert_eq!(
        await_status(&mut host, "cancelled").await["operation"],
        "second"
    );
    req.disconnected().await;
    let cfg = host.ctx.cfg();
    assert_eq!(
        cfg["proactive_care_policy"]["last_skip_reason"],
        "cancelled"
    );
    assert_eq!(cfg["proactive_care_policy"]["last_screen_awareness_at"], "");
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn display_receipt_precedes_success_and_repeat_filter() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    manual.send("probe".into()).await.unwrap();
    model.request().await.answer("测试内容").await;
    loop {
        match host.event().await {
            Event::PresentScreen {
                context,
                text,
                permit,
                reply,
            } => {
                assert!(permit.valid());
                assert_eq!(context["instance"], "id-1");
                assert_eq!(context["character"], "one");
                assert_eq!(context["request"], 1);
                assert!(context["conv_id"].is_null());
                assert_eq!(text, "测试内容");
                assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
                reply.send("presented".into()).unwrap();
                break;
            }
            Event::ScreenStatus(_) => (),
            _ => panic!("unexpected operation before receipt"),
        }
    }
    await_status(&mut host, "presented").await;
    assert!(
        !host.ctx.cfg()["proactive_care_policy"]["last_screen_awareness_at"]
            .as_str()
            .unwrap()
            .is_empty()
    );
    manual.send("probe".into()).await.unwrap();
    let req = model.request().await;
    assert!(req.data.contains("测试内容"));
    req.answer("测试内容！").await;
    assert_eq!(await_status(&mut host, "duplicate").await["request"], 2);
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn disabling_during_pending_receipt_revokes_it() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    manual.send("probe".into()).await.unwrap();
    model.request().await.answer("hello").await;
    loop {
        match host.event().await {
            Event::PresentScreen { mut reply, .. } => {
                host.settings.send_modify(|cfg| {
                    Arc::make_mut(cfg)["screen_awareness_enabled"] = json!(false)
                });
                await_status(&mut host, "disabled").await;
                tokio::time::timeout(Duration::from_secs(2), reply.closed())
                    .await
                    .unwrap();
                assert!(reply.send("presented".into()).is_err());
                break;
            }
            Event::ScreenStatus(_) => (),
            _ => panic!("unexpected operation before receipt"),
        }
    }
    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
    drop(manual);
    task.await.unwrap();
}
