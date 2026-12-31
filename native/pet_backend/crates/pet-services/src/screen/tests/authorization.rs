use super::*;
use std::sync::atomic::{AtomicBool, Ordering};
use tokio::time::timeout;

fn host(model: &Model) -> Host {
    Host::new(
        json!({"screen_awareness_enabled":true,"character":"one","models":[{"character":"one"}],
        "llm_api_url":model.url(),"llm_api_key":"fixture","llm_model_id":"main"}),
        json!({"pets":[{"visible":true,"character":"one","instance":"one-1",
        "position":{"instance":"one-1","w":24,"h":33}}]}),
    )
}

fn synthetic(ctx: &Context, probe: Probe) -> Round {
    Round::new(
        ctx,
        true,
        1,
        Instant::now() + Duration::from_secs(50),
        probe,
    )
}

#[tokio::test]
async fn remaining_deadline_accounts_for_capture_before_the_auxiliary_stage() {
    let main = Model::bind().await;
    let aux = Model::bind().await;
    let host = host(&main);
    host.settings.send_modify(|cfg| {
        let cfg = Arc::make_mut(cfg);
        cfg["screen_awareness_model_mode"] = json!("aux");
        cfg["llm_aux_api_url"] = json!(aux.url());
        cfg["llm_aux_model_id"] = json!("aux");
    });
    let round = Arc::new(Round::new(
        &host.ctx,
        true,
        1,
        Instant::now() + Duration::from_secs(3),
        FIXTURE,
    ));
    let caller = round.clone();
    let (progress, _rx) = watch::channel("checking");
    let worker = tokio::spawn(async move { caller.run(&progress, vec![]).await });
    let request = aux.request().await;
    assert!(round.attempt.get().is_some());
    request.answer("summary").await;
    assert_eq!(worker.await.unwrap(), Err("timeout"));
    assert!(timeout(Duration::from_millis(70), main.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn cancelled_capture_retains_the_only_worker_slot_until_it_returns() {
    static CAPTURING: AtomicBool = AtomicBool::new(false);
    static RELEASE: AtomicBool = AtomicBool::new(false);
    let model = Model::bind().await;
    let host = host(&model);
    let delayed = Probe {
        capture: |width, guard| {
            CAPTURING.store(true, Ordering::Release);
            let deadline = Instant::now() + Duration::from_secs(4);
            while !RELEASE.load(Ordering::Acquire) && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(3));
            }
            (FIXTURE.capture)(width, guard)
        },
        ..FIXTURE
    };
    let (_send, tests) = mpsc::channel(1);
    let (resumed, receiver) = watch::channel(0);
    let mut owner = create(host.ctx.clone(), tests, receiver, delayed);
    let job = Arc::new(synthetic(&host.ctx, delayed));
    let worker = tokio::spawn(async move {
        assert_eq!(owner.execute(job).await, Err("cancelled"));
        owner
    });
    timeout(Duration::from_secs(2), async {
        while !CAPTURING.load(Ordering::Acquire) {
            sleep(Duration::from_millis(2)).await;
        }
    })
    .await
    .unwrap();
    resumed.send(1).unwrap();
    let mut owner = worker.await.unwrap();
    let second = Arc::new(synthetic(&host.ctx, FIXTURE));
    assert_eq!(owner.execute(second).await, Err("busy"));
    RELEASE.store(true, Ordering::Release);
    let _permit = timeout(Duration::from_secs(2), owner.worker.acquire())
        .await
        .unwrap()
        .unwrap();
    assert!(timeout(Duration::from_millis(60), model.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn queued_manual_click_does_not_gain_authority_from_a_later_reenable() {
    let model = Model::bind().await;
    let probe = Probe {
        capture: |_, _| panic!("a stale click cannot request pixels"),
        ..FIXTURE
    };
    let (mut host, manual, _resume, task) = setup(&model, probe);
    manual.send("stale".into()).await.unwrap();
    toggle_screen(&host);
    let status = await_status(&mut host, "changed").await;
    assert_eq!(status["operation"], "stale");
    drop(manual);
    task.await.unwrap();
    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
    assert!(timeout(Duration::from_millis(60), model.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn transient_revocation_after_layout_refuses_pixel_access() {
    static LAYOUT: AtomicBool = AtomicBool::new(false);
    static RELEASE: AtomicBool = AtomicBool::new(false);
    static PIXELS: AtomicBool = AtomicBool::new(false);
    let model = Model::bind().await;
    let host = host(&model);
    let probe = Probe {
        capture: |width, guard| {
            LAYOUT.store(true, Ordering::Release);
            let limit = Instant::now() + Duration::from_secs(3);
            while !RELEASE.load(Ordering::Acquire) && Instant::now() < limit {
                std::thread::sleep(Duration::from_millis(3));
            }
            guard()?;
            PIXELS.store(true, Ordering::Release);
            (FIXTURE.capture)(width, guard)
        },
        ..FIXTURE
    };
    let job = synthetic(&host.ctx, probe);
    let (stage, _rx) = watch::channel("checking");
    let task = spawn_blocking(move || Handle::current().block_on(job.run(&stage, vec![])));
    timeout(Duration::from_secs(2), async {
        while !LAYOUT.load(Ordering::Acquire) {
            sleep(Duration::from_millis(2)).await;
        }
    })
    .await
    .unwrap();
    toggle_screen(&host);
    RELEASE.store(true, Ordering::Release);
    assert_eq!(task.await.unwrap(), Err("changed"));
    assert!(!PIXELS.load(Ordering::Acquire));
    assert!(timeout(Duration::from_millis(60), model.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn stale_bubble_receipt_cannot_resume_speech_or_change_care_history() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["tts_enabled"] = json!(true));
    manual.send("checking".into()).await.unwrap();
    model.request().await.answer("hello").await;
    loop {
        match host.event().await {
            Event::PresentScreen { permit, reply, .. } => {
                assert!(permit.valid());
                toggle_screen(&host);
                // The host is still dispatching previously queued messages.
                // No service poll is needed for the permit to have expired.
                assert!(!permit.valid());
                let _ = reply.send("presented".into());
                break;
            }
            Event::ScreenStatus(_) => (),
            _ => panic!("unexpected operation before receipt"),
        }
    }
    await_status(&mut host, "changed").await;
    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
    assert!(!host.ctx.voice.busy());
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn stale_screen_policy_patch_cannot_commit_after_consent_is_restored() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    manual.send("probe".into()).await.unwrap();
    model.request().await.answer("NO_SPEAK").await;
    loop {
        match host.event().await {
            Event::Patch {
                expected,
                changes,
                permit,
                reply,
            } => {
                assert!(permit.valid());
                assert!(changes["proactive_care_policy"].is_object());
                toggle_screen(&host);
                assert!(!permit.valid());
                let _ = reply.send(permit.valid() && host.patch(&expected, &changes));
                break;
            }
            Event::ScreenStatus(_) => (),
            _ => panic!("unexpected operation"),
        }
    }
    await_status(&mut host, "no_speak").await;
    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn transient_route_revocation_survives_a_coalesced_reenable() {
    let model = Model::bind().await;
    let host = host(&model);
    let round = synthetic(&host.ctx, FIXTURE);
    toggle_screen(&host);
    let (stage, _rx) = watch::channel("checking");
    assert_eq!(round.run(&stage, vec![]).await, Err("changed"));
    assert!(round.attempt.get().is_none());
}

#[tokio::test]
async fn preflight_rejections_do_not_capture_or_pay() {
    let model = Model::bind().await;
    for (reason, expected) in [
        ("disabled", "disabled"),
        ("busy", "busy"),
        ("locked", "safety_unsafe"),
        ("unknown", "safety_unknown"),
        ("quiet", "quiet_hours"),
        ("scene", "scene"),
        ("blocked", "scene"),
        ("config", "config"),
        ("target", "target"),
        ("aux", "config"),
    ] {
        let host = host(&model);
        let mut probe = Probe {
            capture: |_, _| panic!("capture after denial"),
            ..FIXTURE
        };
        let mut cfg = (*host.ctx.cfg()).clone();
        match reason {
            "disabled" => cfg["screen_awareness_enabled"] = json!(false),
            "busy" => host
                .facts
                .send_modify(|facts| Arc::make_mut(facts)["screen_busy"] = json!(true)),
            "locked" => probe.safety = || Err("safety_unsafe"),
            "unknown" => probe.safety = || Err("safety_unknown"),
            "quiet" => {
                cfg["proactive_care_policy"] =
                    json!({"quiet_hours_enabled":true,"quiet_start":"00:00","quiet_end":"23:59"})
            }
            "scene" => {
                cfg["proactive_care_policy"] = json!({"state_rules":{"desktop":{"mode":"silent"}}})
            }
            "blocked" => {
                cfg["proactive_care_policy"] =
                    json!({"state_rules":{"desktop":{"allow_screen_awareness":false}}})
            }
            "config" => cfg["llm_api_key"] = json!(""),
            "aux" => cfg["screen_awareness_model_mode"] = json!("aux"),
            "target" => host
                .facts
                .send_modify(|facts| Arc::make_mut(facts)["pets"] = json!([])),
            _ => unreachable!(),
        }
        host.settings.send_replace(Arc::new(cfg));
        let (progress, _watch) = watch::channel("checking");
        let round = synthetic(&host.ctx, probe);
        assert_eq!(
            round.run(&progress, vec![]).await,
            Err(expected),
            "{reason}"
        );
        assert!(round.attempt.get().is_none());
    }
    assert!(timeout(Duration::from_millis(60), model.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn locked_after_pixel_acquisition_and_capture_errors_never_reach_network() {
    static CAPTURED: AtomicBool = AtomicBool::new(false);
    let model = Model::bind().await;
    let host = host(&model);
    let (progress, _watch) = watch::channel("checking");
    let broken = synthetic(
        &host.ctx,
        Probe {
            capture: |_, _| Err("capture_failed"),
            ..FIXTURE
        },
    );
    assert_eq!(broken.run(&progress, vec![]).await, Err("capture_failed"));
    assert!(broken.attempt.get().is_none());
    let denied = synthetic(
        &host.ctx,
        Probe {
            safety: || {
                if CAPTURED.load(Ordering::Acquire) {
                    Err("safety_unsafe")
                } else {
                    Ok(())
                }
            },
            capture: |width, guard| {
                let image = (FIXTURE.capture)(width, guard)?;
                CAPTURED.store(true, Ordering::Release);
                Ok(image)
            },
            ..FIXTURE
        },
    );
    assert_eq!(denied.run(&progress, vec![]).await, Err("safety_unsafe"));
    assert!(denied.attempt.get().is_none());
    assert!(timeout(Duration::from_millis(60), model.0.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn late_route_user_target_busy_or_lock_change_drops_the_result() {
    static LOCKED: AtomicBool = AtomicBool::new(false);
    for (change, code) in [
        ("instance", "target"),
        ("user", "changed"),
        ("recipient", "changed"),
        ("busy", "busy"),
        ("disabled", "disabled"),
        ("lock", "safety_unknown"),
    ] {
        let model = Model::bind().await;
        let probe = Probe {
            safety: || {
                if LOCKED.load(Ordering::Acquire) {
                    Err("safety_unknown")
                } else {
                    Ok(())
                }
            },
            ..FIXTURE
        };
        let (mut host, manual, _resume, task) = setup(&model, probe);
        manual.send("probe".into()).await.unwrap();
        let request = model.request().await;
        match change {
            "instance" => host
                .facts
                .send_modify(|facts| Arc::make_mut(facts)["pets"][0]["instance"] = json!("new")),
            "user" => host
                .settings
                .send_modify(|cfg| Arc::make_mut(cfg)["user_name"] = json!("other")),
            "recipient" => host
                .settings
                .send_modify(|cfg| Arc::make_mut(cfg)["llm_api_key"] = json!("new")),
            "busy" => host
                .facts
                .send_modify(|facts| Arc::make_mut(facts)["chat_busy"] = json!(true)),
            "disabled" => host
                .settings
                .send_modify(|cfg| Arc::make_mut(cfg)["screen_awareness_enabled"] = json!(false)),
            "lock" => LOCKED.store(true, Ordering::Release),
            _ => unreachable!(),
        }
        if change == "lock" {
            request.answer("must not display").await;
        } else {
            request.disconnected().await;
        }
        let status = await_status(&mut host, code).await;
        assert_eq!(status["request"], 1);
        assert!(host.ctx.cfg()["proactive_care_policy"]["last_care_at"]
            .as_str()
            .is_none_or(str::is_empty));
        assert!(!host.ctx.voice.busy());
        drop(manual);
        task.await.unwrap();
    }
}

#[tokio::test]
async fn revoked_aux_cannot_forward_to_another_receiver() {
    for disable in [true, false] {
        let aux = Model::bind().await;
        let main = Model::bind().await;
        let (mut host, manual, _resume, task) = setup(&main, FIXTURE);
        host.settings.send_modify(|cfg| {
            let cfg = Arc::make_mut(cfg);
            cfg["screen_awareness_model_mode"] = json!("aux");
            cfg["llm_aux_api_url"] = json!(aux.url());
            cfg["llm_aux_model_id"] = json!("aux");
        });
        manual.send("probe".into()).await.unwrap();
        let request = aux.request().await;
        assert_eq!(request.authorization, "Bearer local-fixture");
        assert!(request.data.contains("data:image"));
        host.settings.send_modify(|cfg| {
            let cfg = Arc::make_mut(cfg);
            if disable {
                cfg["screen_awareness_enabled"] = json!(false);
            } else {
                cfg["llm_model_id"] = json!("different");
            }
        });
        request.disconnected().await;
        await_status(&mut host, if disable { "disabled" } else { "changed" }).await;
        assert!(timeout(Duration::from_millis(60), main.0.accept())
            .await
            .is_err());
        drop(manual);
        task.await.unwrap();
    }
}

#[tokio::test]
async fn terminal_auth_failure_is_not_retried_or_exposed() {
    for (mode, expected, token) in [
        ("main", "main_failed", "local-fixture"),
        ("aux", "aux_failed", "aux-fixture"),
    ] {
        let model = Model::bind().await;
        let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
        host.settings.send_modify(|cfg| {
            let cfg = Arc::make_mut(cfg);
            cfg["screen_awareness_model_mode"] = json!(mode);
            cfg["llm_aux_model_id"] = json!("aux");
            cfg["llm_aux_api_key"] = json!("aux-fixture");
        });
        manual.send("probe".into()).await.unwrap();
        let request = model.request().await;
        assert_eq!(request.authorization, format!("Bearer {token}"));
        request.reject().await;
        let status = await_status(&mut host, expected).await;
        assert!(!status.to_string().contains("private provider detail"));
        assert_eq!(host.ctx.cfg()["proactive_care_policy"]["last_care_at"], "");
        assert!(timeout(Duration::from_millis(70), model.0.accept())
            .await
            .is_err());
        drop(manual);
        task.await.unwrap();
    }
}
