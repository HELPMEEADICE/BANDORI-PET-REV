use super::*;
use crate::test_support::{Host, Model};
use tokio::task::JoinHandle;

const FIXTURE: Probe = Probe {
    state: crate::desktop::State::synthetic,
    safety: || Ok(()),
    capture: |width, check| {
        assert_eq!(width, 1920);
        check()?;
        Ok("data:image/png;base64,ZmFrZQ==".into())
    },
};

fn setup(
    model: &Model,
    probe: Probe,
) -> (Host, mpsc::Sender<()>, watch::Sender<u64>, JoinHandle<()>) {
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
    (host, manual, resume, handle)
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
                expected,
                changes,
                reply,
            } => {
                assert!(host.patch(&expected, &changes));
                reply.send(true).unwrap();
            }
            _ => panic!("unexpected host operation awaiting {code}"),
        }
    }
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
    manual.send(()).await.unwrap();
    assert_eq!(await_status(&mut host, "safety_unsafe").await["request"], 1);
    host.facts
        .send_modify(|facts| Arc::make_mut(facts)["pets"][0]["visible"] = json!(false));
    manual.send(()).await.unwrap();
    assert_eq!(await_status(&mut host, "target").await["request"], 2);
    assert!(!host.ctx.data.join("data.db").exists());
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn resume_drops_pending_request_and_does_not_present() {
    let model = Model::bind().await;
    let (mut host, manual, resume, task) = setup(&model, FIXTURE);
    manual.send(()).await.unwrap();
    let req = model.request().await;
    assert!(!req.data.contains("private title"));
    assert!(req.data.contains("sample.exe"));
    manual.send(()).await.unwrap();
    await_status(&mut host, "processing").await;
    resume.send(1).unwrap();
    await_status(&mut host, "cancelled").await;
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
    manual.send(()).await.unwrap();
    model.request().await.answer("测试内容").await;
    loop {
        match host.event().await {
            Event::PresentScreen {
                context,
                text,
                reply,
            } => {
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
    manual.send(()).await.unwrap();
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
    manual.send(()).await.unwrap();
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
