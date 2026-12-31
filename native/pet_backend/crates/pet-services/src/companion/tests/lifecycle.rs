use super::*;
use crate::companion::hub::{Push, Session};

async fn session() -> (Host, Session) {
    let mut host = Host::new(
        json!({
            "active_user_profile":"alpha", "user_profiles":[{"key":"alpha"},{"key":"beta"}],
            "companion_enabled":true, "companion_instance_id":Uuid::new_v4().to_string(),
            "companion_paired_devices":[device(DEVICE)], "companion_device_name":"桌宠测试",
            "llm_api_url":"https://example.invalid/v1","llm_api_key":"fixture-only",
            "llm_model_id":"mock","llm_web_search_enabled":true,
        }),
        Value::Null,
    );
    let ctx = host.ctx.clone();
    let endpoint = Endpoint::load(&ctx, &ctx.cfg()).await.unwrap();
    let hub = Hub::new(ctx.clone(), endpoint);
    let login = auth::Login::Credentials {
        id: DEVICE.to_owned(),
        digest: auth::hash(CREDENTIAL),
    };
    let (client, ()) = tokio::join!(login.authenticate(&ctx), async {
        let Event::Patch {
            expected,
            changes,
            reply,
        } = host.event().await
        else {
            panic!("missing authentication")
        };
        reply.send(host.patch(&expected, &changes)).unwrap();
    });
    (host, hub.listen(client.unwrap()).unwrap())
}

#[tokio::test]
async fn private_requests_cannot_override_origin_or_outlive_an_authorization() {
    let (mut host, session) = session().await;
    let payload = json!({"v":1,"id":"req","method":"chat.send","params":{
        "text":"  hello  ","_profile":"other","mcp":true,"attachments":["ignored"],
        "_stream":"forged","_ifRevision":[1],"origin":"plugin"
    }});
    let (result, ()) = tokio::join!(session.request(&payload), async {
        let Event::Chat {
            source,
            method,
            params,
            reply,
        } = host.event().await
        else {
            panic!("missing private RPC")
        };
        assert_eq!(source, format!("android:{DEVICE}"));
        assert_eq!(method, "chat.send");
        assert_eq!(params, json!({"text":"hello","_profile":"alpha"}));
        reply.send(Ok(json!({"accepted":true}))).unwrap();
    });
    assert_eq!(result, Ok(json!({"accepted":true})));

    let payload = json!({"v":1,"id":"req","method":"state.get"});
    let (result, ()) = tokio::join!(session.request(&payload), async {
        let Event::Chat { method, reply, .. } = host.event().await else {
            panic!("missing state lookup")
        };
        assert_eq!(method, "state.get");
        host.settings
            .send_modify(|cfg| Arc::make_mut(cfg)["active_user_profile"] = json!("beta"));
        let _ = reply.send(Ok(json!({"private":true})));
    });
    assert_eq!(result, Err("PROFILE_UNAVAILABLE"));
    let hello = session.hello().await.unwrap();
    assert_eq!(hello["profileAvailable"], false);
    assert_eq!(hello["state"]["messages"], json!([]));
    assert_eq!(hello["desktopInstanceId"], session.hub.endpoint.id);
    assert_eq!(hello["capabilities"]["mcp"], false);
    assert_eq!(hello["capabilities"]["computerUse"], false);
    assert_eq!(hello["capabilities"]["webSearch"], false);
    assert!(!hello.to_string().contains("fixture-only"));

    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["active_user_profile"] = json!("alpha"));
    let unknown = json!({"v":1,"id":"req","method":"chat.interrupt"});
    assert_eq!(session.request(&unknown).await, Err("METHOD_NOT_FOUND"));
    let oversized =
        json!({"v":1,"id":"req","method":"chat.send","params":{"text":"字".repeat(6000)}});
    assert_eq!(session.request(&oversized).await, Err("INVALID_TEXT"));
    assert!(host.events.try_recv().is_err());
}

async fn publication(session: &mut Session, expected: &str) -> Arc<Value> {
    let item = timeout(TIMEOUT, session.events.recv())
        .await
        .unwrap()
        .unwrap();
    let Push::Update(name, data) = item else {
        panic!("unexpected PCM")
    };
    assert_eq!(name, expected);
    data
}

#[tokio::test]
async fn polling_is_serial_private_conditional_and_stops_with_last_subscriber() {
    let (mut host, mut session) = session().await;
    let hub = session.hub.clone();
    let poll = tokio::spawn(async move { hub.poll().await });
    let delay = Duration::from_millis(280);
    assert!(timeout(delay, host.events.recv()).await.is_err());

    session.ready(true);
    let Event::Chat {
        source,
        method,
        params,
        reply,
    } = host.event().await
    else {
        panic!("missing state RPC")
    };
    assert_eq!(source, "android:state");
    assert_eq!(method, "state.get");
    assert_eq!(params, json!({"_profile":"alpha"}));
    assert!(timeout(delay, host.events.recv()).await.is_err());
    let state = json!({"mode":"private","conversationId":"7","messages":[{"content":"private"}],
        "_revision":["instance",1],"isGenerating":true,"streamingText":"one"});
    reply.send(Ok(state.clone())).unwrap();
    let event = publication(&mut session, "state.changed").await;
    assert_eq!(event["messages"], state["messages"]);
    assert!(event.get("_revision").is_none());
    assert_eq!(
        publication(&mut session, "generation.delta").await["text"],
        "one"
    );

    let Event::Chat { params, reply, .. } = host.event().await else {
        panic!("missing conditional poll")
    };
    assert_eq!(params["_ifRevision"], state["_revision"]);
    reply.send(Ok(state)).unwrap();
    let Event::Chat { reply, .. } = host.event().await else {
        panic!("missing following poll")
    };
    assert!(session.events.try_recv().is_err());
    reply
        .send(Ok(json!({"_unchanged":true,"streamingText":"two"})))
        .unwrap();
    let delta = publication(&mut session, "generation.delta").await;
    assert_eq!(
        *delta,
        json!({"conversationId":"7","text":"two","isGenerating":true})
    );

    let Event::Chat { reply, .. } = host.event().await else {
        panic!("missing last poll")
    };
    session.ready(false);
    reply.send(Ok(json!({"streamingText":"late"}))).unwrap();
    assert!(timeout(delay, host.events.recv()).await.is_err());
    assert!(session.events.try_recv().is_err());
    session.ready(true);
    let Event::Chat { params, .. } = host.event().await else {
        panic!("missing resume poll")
    };
    assert!(params.get("_ifRevision").is_none());
    poll.abort();
    assert!(poll.await.unwrap_err().is_cancelled());
}

#[tokio::test]
async fn pairing_refuses_expired_tokens_invalid_device_and_credential_then_consumes_once() {
    let mut host = Host::new(
        json!({"companion_enabled":true,
        "companion_pairing_token_hash":auth::hash(TOKEN),
        "companion_pairing_expires_at":1,"companion_pairing_profile_key":"alpha",
        "companion_paired_devices":[]}),
        Value::Null,
    );
    let ctx = host.ctx.clone();
    let input = bootstrap()["params"].clone();
    assert_eq!(auth::pair(&ctx, &input).await, Err("PAIRING_EXPIRED"));
    host.settings.send_modify(|cfg| {
        Arc::make_mut(cfg)["companion_pairing_expires_at"] =
            json!(chrono::Utc::now().timestamp_millis() + 60_000)
    });
    let mut invalid = input.clone();
    invalid["deviceId"] = json!("invalid");
    assert_eq!(auth::pair(&ctx, &invalid).await, Err("INVALID_DEVICE_ID"));
    invalid = input.clone();
    invalid["credential"] = json!("short");
    assert_eq!(auth::pair(&ctx, &invalid).await, Err("WEAK_CREDENTIAL"));
    assert!(host.events.try_recv().is_err());
    let mut other = input.clone();
    other["deviceId"] = json!(SECOND);
    let (a, b, ()) = tokio::join!(auth::pair(&ctx, &input), auth::pair(&ctx, &other), async {
        let one = host.event().await;
        let two = host.event().await;
        for command in [one, two] {
            let Event::Patch {
                expected,
                changes,
                reply,
            } = command
            else {
                panic!("missing atomic registration")
            };
            reply.send(host.patch(&expected, &changes)).unwrap();
        }
    });
    assert_ne!(a.is_ok(), b.is_ok());
    assert!(a == Err("PAIRING_EXPIRED") || b == Err("PAIRING_EXPIRED"));
    assert_eq!(
        ctx.cfg()["companion_paired_devices"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(ctx.cfg()["companion_pairing_token_hash"], "");
}
