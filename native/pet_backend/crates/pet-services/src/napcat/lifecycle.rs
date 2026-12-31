//! Port of the previous NapCat thread, duplicate and delivery contracts.
//! Delayed responses are controlled by a real loopback HTTP server. The peer
//! WebSocket, store and every host callback are owned by this fixture.
use super::*;
use crate::{
    test_support::{Host, Model},
    Event,
};
use tokio::net::{TcpListener, TcpStream};
use tokio_tungstenite::{accept_async, tungstenite::protocol::Role, WebSocketStream};

const DEADLINE: Duration = Duration::from_secs(5);
fn message(id: i64) -> String {
    json!({"post_type":"message","message_type":"private","self_id":123,"user_id":7,
        "message_id":id,"message":"fixture","raw_message":"fixture","sender":{"nickname":"tester"}})
    .to_string()
}
fn config(listener: &TcpListener, model: &Model) -> Value {
    json!({"character":"one","llm_custom_system_prompt":"Demo","llm_model_id":"sample",
        "llm_api_key":"synthetic","llm_api_url":model.url(),"napcat_enabled":true,
        "napcat_auto_reply_enabled":true,"napcat_save_policy":"overlay_only",
        "napcat_ws_url":format!("ws://{}/onebot",listener.local_addr().unwrap())})
}
async fn accept(listener: &TcpListener) -> WebSocketStream<TcpStream> {
    let socket = timeout(DEADLINE, listener.accept())
        .await
        .unwrap()
        .unwrap()
        .0;
    timeout(DEADLINE, accept_async(socket))
        .await
        .unwrap()
        .unwrap()
}
async fn reply(ws: &mut WebSocketStream<TcpStream>) -> Value {
    let frame = timeout(DEADLINE, ws.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    serde_json::from_str(frame.to_text().unwrap()).unwrap()
}

#[tokio::test]
async fn successful_send_posts_overlay_only_after_frame() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let model = Model::bind().await;
    let mut host = Host::new(config(&listener, &model), Value::Null);
    let ctx = host.ctx.clone();
    let task = tokio::spawn(async move {
        let cfg = ctx.cfg();
        session(&ctx, &Route::current(&ctx), request(&cfg).unwrap()).await;
    });
    let mut ws = accept(&listener).await;
    ws.send(Message::Text(message(1).into())).await.unwrap();
    let request = model.request().await;
    assert!(request.data.contains("fixture"));
    let Event::Broadcast(incoming, _) = host.event().await else {
        panic!("missing incoming overlay");
    };
    assert!(incoming.contains("fixture"));
    assert!(host.events.try_recv().is_err());
    request.answer("reply").await;
    let action = reply(&mut ws).await;
    assert_eq!(action["action"], "send_private_msg");
    assert_eq!(action["params"]["user_id"], 7);
    assert!(action["params"]["message"]
        .as_str()
        .unwrap()
        .ends_with("reply"));
    let Event::Broadcast(sent, _) = host.event().await else {
        panic!("missing reply overlay");
    };
    assert!(sent.contains("reply") && sent.contains("napcat"));
    assert!(!host.ctx.data.join("data.db").exists());
    ws.close(None).await.unwrap();
    timeout(DEADLINE, task).await.unwrap().unwrap();
}

#[tokio::test]
async fn storage_deduplicates_before_issuing_jobs() {
    let cfg = json!({"napcat_auto_reply_enabled":true});
    let host = Host::new(cfg, Value::Null);
    let route = Route::current(&host.ctx);
    retention(&host.ctx, &route, true).await.unwrap();
    let (input, incoming) = mpsc::channel(4);
    let (jobs, mut received) = mpsc::channel(4);
    for id in [1, 1, 2] {
        input.send(from_wire(&message(id)).unwrap()).await.unwrap();
    }
    drop(input);
    ingest(&host.ctx, &route, incoming, jobs).await;
    let first = received.recv().await.unwrap();
    let second = received.recv().await.unwrap();
    assert_eq!(first["raw_event"]["message_id"], 1);
    assert_eq!(second["raw_event"]["message_id"], 2);
    assert!(received.recv().await.is_none());
}

#[tokio::test]
async fn external_model_never_observes_unscoped_or_other_thread_history() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let model = Model::bind().await;
    let mut cfg = config(&listener, &model);
    cfg["napcat_reply_group_at_only"] = json!(false);
    cfg["napcat_save_policy"] = json!("all");
    let host = Host::new(cfg.clone(), Value::Null);
    for (platform, thread, kind, body) in [
        ("qq", "shared", "private", "PRIVATE_SAME_ID_SECRET"),
        ("qq", "shared", "", "LEGACY_UNSCOPED_SECRET"),
        ("qq", "shared", "group", "CURRENT_GROUP_MESSAGE"),
        ("qq", "other-group", "group", "OTHER_GROUP_SECRET"),
        ("qq", "private-friend", "private", "PRIVATE_FRIEND_SECRET"),
        ("discord", "shared", "group", "OTHER_PLATFORM_SECRET"),
    ] {
        external::store(
            &host.ctx,
            json!({"platform":platform,"thread_id":thread,"chat_type":kind,
            "text":body,"sender_name":"sender"}),
            &host.ctx.routes.napcat.issue(),
        )
        .await
        .unwrap();
    }
    for thread in ["shared", ""] {
        let event = json!({"platform":"qq","thread_id":thread,"chat_type":"group","text":"hello",
            "raw_event":{"message_type":"group","group_id":7,"user_id":11}});
        let ctx = host.ctx.clone();
        let job = tokio::spawn(async move { prepare(&ctx, &Route::current(&ctx), event).await });
        let request = model.request().await;
        assert_eq!(
            request.data.contains("CURRENT_GROUP_MESSAGE"),
            !thread.is_empty()
        );
        assert!(!request.data.contains("SECRET"));
        request.answer("hello").await;
        assert!(job.await.unwrap().is_some());
    }
}

#[test]
fn cq_mentions_and_access_token_keep_exact_boundaries() {
    for (line, expected) in [
        ("[CQ:at,qq=1234] other", false),
        ("[CQ:at,qq=123,name=BandoriPet] hi", true),
        ("[CQ:at,name=BandoriPet,qq=123] hi", true),
    ] {
        assert_eq!(
            mentions_self(&json!({"self_id":123,"raw_message":line})),
            expected
        );
    }
    let cfg = json!({"napcat_ws_url":"ws://127.0.0.1:3001/onebot?client=bandori","napcat_access_token":"a&b#c=d"});
    let req = request(&cfg).unwrap();
    let parsed = Url::parse(&req.uri().to_string()).unwrap();
    let query = parsed
        .query_pairs()
        .into_owned()
        .collect::<std::collections::HashMap<_, _>>();
    assert_eq!(query["client"], "bandori");
    assert_eq!(query["access_token"], "a&b#c=d");
}

#[tokio::test]
async fn rejected_socket_write_never_posts_success() {
    let mut host = Host::new(json!({}), Value::Null);
    let (stream, partner) = tokio::io::duplex(64);
    let mut ws = WebSocketStream::from_raw_socket(stream, Role::Client, None).await;
    drop(partner);
    let outbound = Outbound {
        action: json!({"foo":1}),
        text: "reply".into(),
        character: "one".into(),
    };
    assert!(!deliver(&host.ctx, &Route::current(&host.ctx), &mut ws, outbound).await);
    assert!(host.events.try_recv().is_err());
}

#[tokio::test]
async fn timeout_cancels_model_socket_without_reply() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let model = Model::bind().await;
    let host = Host::new(config(&listener, &model), Value::Null);
    let (jobs, incoming) = mpsc::channel(1);
    let (result, mut output) = mpsc::channel(1);
    let ctx = host.ctx.clone();
    let worker = tokio::spawn(async move {
        generate(
            &ctx,
            &Route::current(&ctx),
            incoming,
            result,
            Duration::from_millis(750),
        )
        .await;
    });
    jobs.send(from_wire(&message(1)).unwrap()).await.unwrap();
    model.request().await.disconnected().await;
    drop(jobs);
    timeout(DEADLINE, worker).await.unwrap().unwrap();
    assert!(output.recv().await.is_none());
}

#[tokio::test]
async fn error_cancellation_and_reconnect_discard_pending_generation() {
    for case in [
        "socket_error",
        "cancelled",
        "reconnected",
        "re_enabled",
        "retention",
    ] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let second = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let model = Model::bind().await;
        let mut host = Host::new(config(&listener, &model), Value::Null);
        let worker = tokio::spawn(supervise(host.ctx.clone()));
        let mut ws = accept(&listener).await;
        ws.send(Message::Text(message(4).into())).await.unwrap();
        let req = model.request().await;
        assert!(matches!(host.event().await, Event::Broadcast(_, permit) if permit.valid()));
        if case == "socket_error" {
            drop(ws);
        } else if case == "cancelled" {
            host.settings
                .send_modify(|cfg| Arc::make_mut(cfg)["napcat_enabled"] = json!(false));
        } else if matches!(case, "re_enabled" | "retention") {
            let old = host.ctx.cfg();
            let mut interim = (*old).clone();
            if case == "retention" {
                interim["napcat_private_retention_days"] = json!(4);
            } else {
                interim["napcat_enabled"] = json!(false);
            }
            host.ctx.routes.reload(&host.settings, interim);
            host.ctx.routes.reload(&host.settings, (*old).clone());
            let mut replacement = accept(&listener).await;
            assert!(timeout(Duration::from_millis(80), replacement.next())
                .await
                .is_err());
        } else {
            host.settings
                .send_replace(Arc::new(config(&second, &model)));
            let mut replacement = accept(&second).await;
            assert!(timeout(Duration::from_millis(80), replacement.next())
                .await
                .is_err());
        }
        req.disconnected().await;
        assert!(host.events.try_recv().is_err());
        worker.abort();
        assert!(worker.await.unwrap_err().is_cancelled());
    }
}
