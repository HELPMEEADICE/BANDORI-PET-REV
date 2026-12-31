use super::*;
use tokio::time::timeout;

#[tokio::test]
async fn recipient_name_uses_display_name_and_not_internal_profile_keys() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    std::fs::write(
        host.ctx.assets.join("outfit.json"),
        r#"{"characters":{"moca":{"display":"Moca"}}}"#,
    )
    .unwrap();
    for (mode, name, key, expected) in [
        ("off", "Yuki", "anon", "Yuki"),
        ("off", "Jane", "profile-123", "Jane"),
        ("role", "Jane", "profile-123", "Moca"),
        ("off", "", "profile-123", "当前用户"),
    ] {
        host.settings.send_modify(|cfg| {
            let cfg = Arc::make_mut(cfg);
            cfg["user_name"] = json!(name);
            cfg["active_user_profile"] = json!(key);
            cfg["pov_mode"] = json!(mode);
            cfg["pov_role_character"] = json!("moca");
            cfg["language"] = json!("zh_CN");
        });
        manual.send("probe".into()).await.unwrap();
        let request = model.request().await;
        assert!(request.data.contains(expected));
        assert!(!request.data.contains("profile-123"));
        request.answer("NO_SPEAK").await;
        await_status(&mut host, "no_speak").await;
    }
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn each_compact_receipt_controls_cooldown_and_speech() {
    for (receipt, expected, success) in [
        ("presented", "presented", true),
        ("history_failed", "history_failed", true),
        ("changed", "changed", false),
        ("timeout", "timeout", false),
        ("cancelled", "cancelled", false),
        ("error", "presentation_failed", false),
    ] {
        let model = Model::bind().await;
        let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
        host.settings
            .send_modify(|cfg| Arc::make_mut(cfg)["tts_enabled"] = json!(true));
        manual.send("probe".into()).await.unwrap();
        model.request().await.answer("hello").await;
        loop {
            match host.event().await {
                Event::PresentScreen { text, reply, .. } => {
                    assert_eq!(text, "hello");
                    assert!(!host.ctx.voice.busy());
                    assert!(host.ctx.cfg()["proactive_care_policy"].is_null());
                    reply.send(receipt.to_owned()).unwrap();
                    break;
                }
                Event::ScreenStatus(_) => (),
                _ => panic!("unexpected side effect before real presentation"),
            }
        }
        await_status(&mut host, expected).await;
        assert_eq!(host.ctx.voice.busy(), success);
        assert_eq!(
            host.ctx.cfg()["proactive_care_policy"]["last_screen_awareness_at"]
                .as_str()
                .is_some_and(|s| !s.is_empty()),
            success
        );
        drop(manual);
        task.await.unwrap();
    }
}

#[tokio::test]
async fn a_pending_screen_remark_cannot_be_spoken_by_a_new_or_reenabled_provider() {
    for change in ["enable", "provider", "revoke_restore"] {
        let model = Model::bind().await;
        let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
        let mut cfg = (*host.ctx.cfg()).clone();
        cfg["tts_enabled"] = json!(change != "enable");
        cfg["tts_api_url"] = json!(model.url());
        host.ctx.routes.reload(&host.settings, cfg.clone());
        manual.send("probe".into()).await.unwrap();
        model.request().await.answer("screen remark").await;
        let reply = loop {
            match host.event().await {
                Event::PresentScreen { reply, .. } => break reply,
                Event::ScreenStatus(_) => (),
                _ => panic!("unexpected event before presentation"),
            }
        };
        match change {
            "enable" => cfg["tts_enabled"] = json!(true),
            "provider" => cfg["tts_api_url"] = json!(format!("{}/different", model.url())),
            _ => {
                let mut off = cfg.clone();
                off["tts_enabled"] = json!(false);
                host.ctx.routes.reload(&host.settings, off);
            }
        }
        host.ctx.routes.reload(&host.settings, cfg);
        reply.send("presented".to_owned()).unwrap();
        await_status(&mut host, "presented").await;
        assert!(!host.ctx.voice.busy(), "stale voice queued after {change}");
        assert!(
            host.ctx.cfg()["proactive_care_policy"]["last_screen_awareness_at"]
                .as_str()
                .is_some_and(|s| !s.is_empty())
        );
        drop(manual);
        task.await.unwrap();
    }
}

#[tokio::test]
async fn system_requires_real_submission_and_deduplicates_only_for_same_profile() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    host.facts.send_modify(|facts| {
        let facts = Arc::make_mut(facts);
        facts["notification_available"] = json!(true);
        facts["characters"] = json!(["one", "two"]);
    });
    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["screen_awareness_display_mode"] = json!("system"));
    for (index, code) in [
        "notification_unavailable",
        "notification_submitted",
        "duplicate",
        "notification_submitted",
        "notification_submitted",
    ]
    .into_iter()
    .enumerate()
    {
        if index == 3 {
            host.settings
                .send_modify(|cfg| Arc::make_mut(cfg)["user_name"] = json!("changed"));
        } else if index == 4 {
            host.settings
                .send_modify(|cfg| Arc::make_mut(cfg)["models"] = json!([{"character":"two"}]));
        }
        manual.send("probe".into()).await.unwrap();
        model
            .request()
            .await
            .answer(if index == 2 {
                "Different!"
            } else {
                "different"
            })
            .await;
        if code != "duplicate" {
            loop {
                match host.event().await {
                    Event::Notify { reply, text, .. } => {
                        assert_eq!(text, "different");
                        reply.send(index != 0).unwrap();
                        break;
                    }
                    Event::ScreenStatus(_) => (),
                    _ => panic!("expected a system notification"),
                }
            }
        }
        let status = await_status(&mut host, code).await;
        assert_eq!(status["request"], index + 1);
    }
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn direct_and_auxiliary_output_control_and_prompt_boundaries() {
    let main = Model::bind().await;
    let aux = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&main, FIXTURE);
    host.settings.send_modify(|cfg| {
        let cfg = Arc::make_mut(cfg);
        cfg["llm_aux_api_url"] = json!(aux.url());
        cfg["llm_aux_api_key"] = json!("aux-fixture");
        cfg["llm_aux_model_id"] = json!("summary");
    });
    for (mode, answer, code) in [
        ("main", "[smile]NO_SPEAK", "no_speak"),
        ("main", "NO_VISION", "vision_unavailable"),
        ("main", "", "empty_output"),
        ("main", "<think>hidden</think>", "empty_output"),
        ("main", &"x".repeat(401), "invalid_format"),
        ("aux", "NO_SPEAK", "no_speak"),
        ("aux", "NO_VISION", "vision_unavailable"),
    ] {
        host.settings
            .send_modify(|cfg| Arc::make_mut(cfg)["screen_awareness_model_mode"] = json!(mode));
        manual.send("probe".into()).await.unwrap();
        if mode == "aux" {
            let request = aux.request().await;
            assert_eq!(request.authorization, "Bearer aux-fixture");
            assert!(request.data.contains("data:image"));
            request.answer("safe-observation").await;
        }
        let request = main.request().await;
        assert_eq!(request.authorization, "Bearer local-fixture");
        assert_eq!(request.data.contains("safe-observation"), mode == "aux");
        assert_eq!(request.data.contains("data:image"), mode == "main");
        assert!(!request.data.contains("private title"));
        request.answer(answer).await;
        await_status(&mut host, code).await;
        assert_eq!(host.ctx.cfg()["proactive_care_policy"]["last_care_at"], "");
    }
    for answer in ["NO_VISION", "```text\nNO_VISION\n```"] {
        manual.send("probe".into()).await.unwrap();
        aux.request().await.answer(answer).await;
        await_status(&mut host, "vision_unavailable").await;
        assert!(timeout(Duration::from_millis(60), main.0.accept())
            .await
            .is_err());
    }
    drop(manual);
    task.await.unwrap();
}

#[tokio::test]
async fn changed_conversation_never_receives_a_late_answer() {
    let model = Model::bind().await;
    let (mut host, manual, _resume, task) = setup(&model, FIXTURE);
    manual.send("probe".into()).await.unwrap();
    let request = model.request().await;
    let user = pet_agent::user_key(&host.ctx.cfg());
    let conv = host
        .ctx
        .store
        .call(
            "create_conversation",
            json!({"character":"one","user_key":user,
        "title":"new"}),
        )
        .await
        .unwrap();
    host.ctx
        .store
        .call(
            "add_message",
            json!({"conversation_id":conv,"role":"user","content":"new tail",
        "reasoning_content":"","attachments_json":"","tool_trace_json":""}),
        )
        .await
        .unwrap();
    request.answer("old answer").await;
    await_status(&mut host, "changed").await;
    assert_eq!(host.ctx.cfg()["proactive_care_policy"]["last_care_at"], "");
    drop(manual);
    task.await.unwrap();
}
