use super::*;
use crate::{tools::Tools, CancelToken};
use pet_llm::Call;
use reqwest::Client;

fn connector(url: &str) -> Value {
    json!({
        "llm_api_url":url,"llm_model_id":"mock","llm_api_mode":"responses",
        "llm_mcp_enabled":true,"llm_mcp_use_native":true,
        "llm_mcp_servers":[{"transport":"native","label":"fixture","connector_id":"local",
            "require_approval":"never","allowed_tools":["clock"],"authorization":"synthetic-token"}]
    })
}

fn local_listener() -> TcpListener {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    listener
}

fn next_request(listener: &TcpListener) -> (TcpStream, Value) {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let mut socket = loop {
        match listener.accept() {
            Ok((socket, _)) => break socket,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(
                    std::time::Instant::now() < deadline,
                    "missing local request"
                );
                thread::sleep(Duration::from_millis(5));
            }
            Err(e) => panic!("{e}"),
        }
    };
    socket.set_nonblocking(false).unwrap();
    let (_, body) = read_request(&mut socket);
    (socket, body)
}

fn respond(mut socket: TcpStream, content_type: &str, reply: &str) {
    write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{reply}", reply.len()).unwrap();
}

fn proxy_config(proxy: &TcpListener, model: &TcpListener) -> Value {
    json!({
        "llm_api_url":format!("http://{}/v1", model.local_addr().unwrap()),
        "llm_model_id":"mock", "llm_mcp_enabled":true,
        "llm_mcp_servers":[{"transport":"http","label":"demo","require_approval":"never",
            "url":format!("http://{}/mcp", proxy.local_addr().unwrap()), "allowed_tools":["clock"]}]
    })
}

fn pending_discovery(proxy: &TcpListener) -> TcpStream {
    let (socket, init) = next_request(proxy);
    assert_eq!(init["method"], "initialize");
    let result = json!({"jsonrpc":"2.0","id":init["id"],"result":{"protocolVersion":"2025-06-18"}});
    respond(socket, "application/json", &result.to_string());
    let (socket, initialized) = next_request(proxy);
    assert_eq!(initialized["method"], "notifications/initialized");
    respond(socket, "application/json", "");
    let (socket, list) = next_request(proxy);
    assert_eq!(list["method"], "tools/list");
    assert_eq!(list["id"], 3);
    socket
}

fn assert_no_requests(listener: &TcpListener) {
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[test]
fn revocation_while_discovering_prevents_contacting_the_next_proxy() {
    let first = local_listener();
    let second = local_listener();
    let model = local_listener();
    let mut cfg = proxy_config(&first, &model);
    let mut other = proxy_config(&second, &model)["llm_mcp_servers"][0].take();
    other["label"] = json!("second");
    cfg["llm_mcp_servers"].as_array_mut().unwrap().push(other);
    let (dir, svc) = setup(cfg.clone());
    let (_token, stream) = svc.send(&private(&svc), "clock".into(), vec![]);
    let socket = pending_discovery(&first);
    cfg["llm_mcp_servers"][1]["require_approval"] = json!("always");
    fs::write(dir.path().join("config.json"), cfg.to_string()).unwrap();
    respond(
        socket,
        "application/json",
        r#"{"jsonrpc":"2.0","id":3,"result":{"tools":[]}}"#,
    );
    assert!(matches!(events(stream).last(), Some(ReplyEvent::Error(e)) if e.contains("MCP")));
    assert_no_requests(&second);
    assert_no_requests(&model);
}

#[test]
fn cancelled_discovery_releases_the_pending_http_request_without_a_model_call() {
    let proxy = local_listener();
    let model = local_listener();
    let (_dir, svc) = setup(proxy_config(&proxy, &model));
    let (token, stream) = svc.send(&private(&svc), "clock".into(), vec![]);
    let mut socket = pending_discovery(&proxy);
    token.cancel();
    assert!(matches!(events(stream).last(), Some(ReplyEvent::Cancelled)));
    match socket.read(&mut [0u8; 1]) {
        Ok(0) => {}
        Err(error)
            if matches!(
                error.kind(),
                std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::ConnectionAborted
            ) => {}
        other => panic!("cancelled proxy remained live: {other:?}"),
    }
    assert_no_requests(&model);
}

#[test]
fn a_revoked_proxy_result_cannot_leave_the_machine_in_a_follow_up() {
    let proxy = local_listener();
    let model = local_listener();
    let mut cfg = proxy_config(&proxy, &model);
    let (dir, svc) = setup(cfg.clone());
    let conv = private(&svc);
    let (_token, stream) = svc.send(&conv, "clock".into(), vec![]);
    respond(
        pending_discovery(&proxy),
        "application/json",
        r#"{"jsonrpc":"2.0","id":3,"result":{"tools":[{"name":"clock"}]}}"#,
    );
    let (socket, first) = next_request(&model);
    assert!(first["tools"].to_string().contains("mcp__demo__clock"));
    respond(
        socket,
        "text/event-stream",
        &tool_call("mcp__demo__clock", json!({})),
    );
    let (socket, call) = next_request(&proxy);
    assert_eq!(call["method"], "tools/call");
    cfg["llm_mcp_servers"][0]["enabled"] = json!(false);
    fs::write(dir.path().join("config.json"), cfg.to_string()).unwrap();
    let result = json!({"jsonrpc":"2.0","id":call["id"],
        "result":{"content":[{"type":"text","text":"synthetic-private-result"}]}});
    respond(socket, "application/json", &result.to_string());
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        assert!(
            std::time::Instant::now() < deadline,
            "missing revocation error"
        );
        if let Ok((mut socket, _)) = model.accept() {
            socket.set_nonblocking(false).unwrap();
            let (_, body) = read_request(&mut socket);
            assert!(
                !body.to_string().contains("synthetic-private-result"),
                "proxy response forwarded to model after revocation"
            );
            panic!("unexpected model request after revocation");
        }
        match stream.recv_timeout(Duration::from_millis(20)) {
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
            Err(mpsc::RecvTimeoutError::Disconnected) => panic!("missing revocation error"),
            Ok(ReplyEvent::Error(e)) => {
                assert!(e.contains("MCP") && !e.contains("synthetic-private-result"));
                break;
            }
            Ok(event) => assert!(!format!("{event:?}").contains("synthetic-private-result")),
        }
    }
    assert_no_requests(&model);
    assert_eq!(svc.history(&conv, None, 5).unwrap().len(), 1);
}

#[test]
fn provider_credentials_are_not_sent_again_after_revocation_during_a_round() {
    let listener = local_listener();
    let mut cfg = connector(&format!("http://{}/v1", listener.local_addr().unwrap()));
    let (dir, svc) = setup(cfg.clone());
    let (_token, stream) = svc.send(&private(&svc), "time?".into(), vec![]);
    let (socket, body) = next_request(&listener);
    assert!(body["tools"].as_array().unwrap().iter().any(|tool| {
        tool["type"] == "mcp"
            && tool["allowed_tools"] == json!(["clock"])
            && tool["authorization"] == "synthetic-token"
    }));
    cfg["llm_mcp_servers"][0]["require_approval"] = json!("always");
    fs::write(dir.path().join("config.json"), cfg.to_string()).unwrap();
    let reply = json!({"type":"response.completed","response":{"output":[
        {"type":"function_call","call_id":"poke-id","name":"poke_user","arguments":"{}"}
    ]}});
    let reply = format!("data: {reply}\n\n");
    respond(socket, "text/event-stream", &reply);
    let result = events(stream);
    assert!(matches!(result.last(),Some(ReplyEvent::Error(error)) if error.contains("MCP")));
    assert!(!format!("{result:?}").contains("synthetic-token"));
    assert_no_requests(&listener);
}

#[tokio::test]
async fn native_connector_scope_provider_and_cancellation_are_checked_before_dispatch() {
    let cfg = connector("http://127.0.0.1:1/v1");
    let (dir, svc) = setup(cfg.clone());
    let token = CancelToken::new();
    let mut tools = Tools::new(&cfg, &svc, false, true, &token).await.unwrap();
    tools.verify_outbound(&svc, &cfg, &token).unwrap();
    for (path, value) in [
        ("/llm_mcp_enabled", json!(false)),
        ("/llm_mcp_use_native", json!(false)),
        ("/llm_model_id", json!("other")),
        ("/llm_api_url", json!("http://127.0.0.1:2/v1")),
        ("/llm_mcp_servers/0/allowed_tools", json!(["read"])),
        ("/llm_mcp_servers/0/authorization", json!("replaced")),
    ] {
        let mut changed = cfg.clone();
        *changed.pointer_mut(path).unwrap() = value;
        fs::write(dir.path().join("config.json"), changed.to_string()).unwrap();
        assert!(tools.verify_outbound(&svc, &cfg, &token).is_err(), "{path}");
    }
    fs::write(dir.path().join("config.json"), cfg.to_string()).unwrap();
    for invalid in [
        json!(null),
        json!([null]),
        json!({"read":true}),
        json!(" , "),
    ] {
        let mut malformed = cfg.clone();
        malformed["llm_mcp_servers"][0]["allowed_tools"] = invalid;
        let denied = Tools::new(&malformed, &svc, false, true, &token)
            .await
            .unwrap();
        let mut body = json!({});
        denied.apply(&mut body, true);
        assert!(!body.to_string().contains("synthetic-token"));
    }
    for url in [
        "file:///private",
        "http://user:pass@example.invalid",
        "https://example.invalid/#token",
    ] {
        let mut malformed = cfg.clone();
        let server = &mut malformed["llm_mcp_servers"][0];
        server["connector_id"] = Value::Null;
        server["url"] = json!(url);
        let denied = Tools::new(&malformed, &svc, false, true, &token)
            .await
            .unwrap();
        let mut body = json!({});
        denied.apply(&mut body, true);
        assert!(!body.to_string().contains("synthetic-token"));
        assert!(denied.warnings.iter().all(|warning| !warning.contains(url)));
    }
    token.cancel();
    assert!(tools.verify_outbound(&svc, &cfg, &token).is_err());
    assert!(Tools::new(&cfg, &svc, false, true, &token).await.is_err());
    let request = call("create_alarm", r#"{"time":"10:30"}"#);
    assert!(tools
        .execute(&svc, &Client::new(), &request, &token)
        .await
        .is_err());
    assert_eq!(svc.settings().unwrap(), cfg);
}

#[test]
fn token_summary_paginates_without_model_or_mcp_and_keeps_profiles_separate() {
    use crate::model::Source;
    let cfg = json!({
        "llm_chat_history_message_limit":0, "llm_compact_history_message_limit":9,
        "llm_mcp_enabled":true,"llm_mcp_servers":[{"enabled":true,"require_approval":"never","command":"invalid"}]
    });
    let (_tmp, svc) = setup(cfg.clone());
    let conv = private(&svc);
    let other = group(&svc);
    let token = CancelToken::new();
    for i in 0..144 {
        if i % 2 == 0 {
            user(&svc, &conv, "用户");
        } else {
            svc.insert(
                &conv,
                Message {
                    role: "assistant".into(),
                    content: "猫".into(),
                    tool_trace: if i == 1 {
                        json!({"llm_usage":{"total_tokens":77,"input_tokens":75,"output_tokens":2}})
                    } else {
                        Value::Null
                    },
                    ..Default::default()
                },
            )
            .unwrap();
        }
    }
    let view = svc
        .context_usage(&conv, &cfg, Source::Desktop, &token)
        .unwrap();
    assert_eq!(view["message_count"], 144);
    assert_eq!(view["next_history_message_count"], 144);
    assert_eq!(view["request_count"], 72);
    assert_eq!(view["estimated_request_count"], 71);
    assert_eq!(view["output_tokens"], 73);
    assert_eq!(view["estimated"], true);
    let small = svc
        .context_usage(&conv, &cfg, Source::Compact, &token)
        .unwrap();
    assert_eq!(small["next_history_message_count"], 9);
    assert!(small["input_tokens"].as_u64().unwrap() < view["input_tokens"].as_u64().unwrap());
    assert_eq!(
        svc.context_usage(&other, &cfg, Source::Desktop, &token)
            .unwrap()["message_count"],
        0
    );
    token.cancel();
    assert!(svc
        .context_usage(&conv, &cfg, Source::Desktop, &token)
        .is_err());
}

fn call(name: &str, args: &str) -> Call {
    Call {
        name: name.into(),
        arguments: args.into(),
        ..Default::default()
    }
}

#[tokio::test]
async fn malformed_arguments_and_untrusted_remote_calls_never_dispatch() {
    let cfg = json!({
        "llm_mcp_enabled":true, "computer_use_enabled":true,
        "llm_web_search_enabled":true, "llm_web_fetch_enabled":true,
        "llm_auto_continue_enabled":true, "llm_auto_continue_max_turns": 1e220
    });
    let (_tmp, svc) = setup(cfg.clone());
    let client = Client::new();
    let token = CancelToken::new();
    for responses in [true, false] {
        let mut local = Tools::new(&cfg, &svc, false, responses, &token)
            .await
            .unwrap();
        let mut remote = Tools::new(&cfg, &svc, true, responses, &token)
            .await
            .unwrap();
        let mut body = json!({});
        remote.apply(&mut body, responses);
        assert!(remote.empty() && body.get("tools").is_none());
        local.apply(&mut body, responses);
        let specs = body["tools"].to_string();
        for builtin in [
            "web_search",
            "web_fetch",
            "create_alarm",
            "start_pomodoro",
            "continue_conversation",
        ] {
            assert!(specs.contains(builtin), "{builtin}");
        }

        for name in [
            "create_alarm",
            "start_pomodoro",
            "mcp__server__tool",
            "computer_click",
            "web_search",
            "web_fetch",
            "poke_user",
            "continue_conversation",
            "plugin_command",
        ] {
            let denied = remote
                .execute(&svc, &client, &call(name, "{}"), &token)
                .await
                .unwrap_err();
            assert!(denied.contains("无权"), "{name}: {denied}");
            for args in [r#"{"value":"#, "[1]", "42", "null"] {
                let error = local
                    .execute(&svc, &client, &call(name, args), &token)
                    .await
                    .unwrap_err();
                assert!(
                    error.contains(if args == "{\"value\":" {
                        "合法 JSON"
                    } else {
                        "对象"
                    }),
                    "{name}: {error}"
                );
                assert!(local.changes.is_none() && local.poke.is_none());
            }
        }
        assert_eq!(svc.settings().unwrap(), cfg);
        let continuation = call("continue_conversation", "{}");
        for remaining in (0..4).rev() {
            let reply = local
                .execute(&svc, &client, &continuation, &token)
                .await
                .unwrap();
            assert!(reply.contains(&format!("剩余 {remaining} 次")));
        }
        assert!(local
            .execute(&svc, &client, &continuation, &token)
            .await
            .is_err());
    }
}
