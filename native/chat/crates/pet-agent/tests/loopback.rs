//! All model traffic here terminates at a listener owned by this test.
use pet_agent::{list_models, test_connection, Agent, PromptStore};
use serde_json::{json, Value};
use std::{
    fs,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    task::JoinHandle,
    time::timeout,
};

#[derive(Debug)]
struct Request {
    path: String,
    auth: String,
    agents: Vec<String>,
    body: Value,
}

#[tokio::test]
async fn auxiliary_generation_does_not_speak_private_reasoning() {
    let (cfg, requests) = server(vec![
        (
            200,
            json!({"choices":[{"message":{"content":"<thinking>private</thinking>你好"}}]}),
        ),
        (
            200,
            json!({"choices":[{"message":{"content":"secret</analysis>翻译<think>hidden"}}]}),
        ),
        (
            200,
            json!({"choices":[{"message":{"content":"<think>private only"}}]}),
        ),
    ])
    .await;
    let ep = pet_llm::Endpoint::new(&cfg, true).unwrap();
    for expected in ["你好", "翻译"] {
        let answer = ep
            .generate(json!([{"role":"user","content":"translate"}]))
            .await
            .unwrap();
        assert_eq!(answer, expected);
    }
    let error = ep.generate(json!([])).await.unwrap_err();
    assert!(!error.contains("private"));
    for request in requests.await.unwrap() {
        assert_eq!(request.agents, [pet_llm::OPENAI_COMPAT_USER_AGENT]);
        assert_eq!(request.auth, "Bearer aux-test-key");
    }
}

async fn server(replies: Vec<(u16, Value)>) -> (Value, JoinHandle<Vec<Request>>) {
    server_with_revocation(replies, None).await
}

async fn server_with_revocation(
    replies: Vec<(u16, Value)>,
    revoked: Option<Arc<AtomicBool>>,
) -> (Value, JoinHandle<Vec<Request>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let url = format!("http://{addr}/v1");
    let cfg = json!({
        "llm_api_url":url,"llm_api_key":"local-test-key","llm_model_id":"standard",
        "llm_aux_api_url":url,"llm_aux_api_key":"aux-test-key","llm_aux_model_id":"aux",
        "llm_api_mode":"responses","llm_enable_thinking":true,
        "llm_aux_enable_thinking":false, "timeout_ms":3000,
        "secret_unrelated_field":"should-not-be-sent"
    });
    let task = tokio::spawn(async move {
        let mut requests = Vec::new();
        for (status, body) in replies {
            let (socket, _) = timeout(Duration::from_secs(5), listener.accept())
                .await
                .unwrap()
                .unwrap();
            let mut stream = BufReader::new(socket);
            let mut line = String::new();
            stream.read_line(&mut line).await.unwrap();
            let path = line.trim().to_owned();
            let mut len = 0;
            let mut auth = String::new();
            let mut agents = Vec::new();
            loop {
                line.clear();
                assert_ne!(stream.read_line(&mut line).await.unwrap(), 0);
                if line == "\r\n" {
                    break;
                }
                let (key, value) = line.split_once(':').unwrap();
                match key.to_ascii_lowercase().as_str() {
                    "content-length" => len = value.trim().parse().unwrap(),
                    "authorization" => auth = value.trim().to_owned(),
                    "user-agent" => agents.push(value.trim().to_owned()),
                    _ => {}
                }
            }
            let mut buf = vec![0; len];
            stream.read_exact(&mut buf).await.unwrap();
            let input = if len == 0 {
                Value::Null
            } else {
                serde_json::from_slice(&buf).unwrap()
            };
            assert!(!input.to_string().contains("should-not-be-sent"));
            requests.push(Request {
                path,
                body: input,
                auth,
                agents,
            });
            let data = body.to_string();
            let redirect = if matches!(status, 301..=303 | 307 | 308) {
                if let Some(flag) = &revoked {
                    flag.store(true, Ordering::Release);
                }
                let location = body["location"]
                    .as_str()
                    .unwrap_or("http://localhost:$port/never-follow")
                    .replace("$port", &addr.port().to_string());
                format!("Location: {location}\r\n")
            } else {
                String::new()
            };
            let response=format!("HTTP/1.1 {status} Status\r\n{redirect}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",data.len());
            stream
                .get_mut()
                .write_all(response.as_bytes())
                .await
                .unwrap();
        }
        requests
    });
    (cfg, task)
}

fn answer(text: &str) -> (u16, Value) {
    (200, json!({"choices":[{"message":{"content":text}}]}))
}

#[tokio::test]
async fn unsaved_profile_fallback_models_and_sanitized_failure() {
    let (cfg, server) = server(vec![
        (404, json!({"error":"private-provider-message"})),
        answer("Hi"),
        (200, json!({"data":[{"id":"z"},{"id":"a"},{"id":""},{}]})),
        (401, json!({"message":"private-provider-message"})),
    ])
    .await;
    test_connection(&cfg).await.unwrap();
    let edits = json!({"api_key":"edited","api_url":cfg["llm_api_url"],"model_id":"other","timeout_ms":3000});
    assert_eq!(list_models(&edits).await.unwrap(), ["a", "z"]);
    assert_eq!(
        test_connection(&edits).await.unwrap_err(),
        "HTTP 401 (api_key)"
    );
    let requests = server.await.unwrap();
    assert_eq!(requests[0].path, "POST /v1/responses HTTP/1.1");
    assert_eq!(requests[1].path, "POST /v1/chat/completions HTTP/1.1");
    assert_eq!(requests[2].path, "GET /v1/models HTTP/1.1");
    assert_eq!(requests[2].auth, "Bearer edited");
    assert_eq!(requests[3].body["model"], "other");
}

#[tokio::test]
async fn settings_timeout_closes_an_unresponsive_request() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    // Allow a cold HTTP client to send the request on a loaded CI runner.
    let cfg = json!({"api_url":format!("http://{}",listener.local_addr().unwrap()),"model_id":"x","timeout_ms":1500});
    let wait = async {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut buf = Vec::new();
        socket.read_to_end(&mut buf).await.unwrap();
        assert!(!buf.is_empty());
    };
    let (outcome, ()) = timeout(Duration::from_secs(6), async {
        tokio::join!(test_connection(&cfg), wait)
    })
    .await
    .unwrap();
    assert!(outcome.is_err());
}

#[tokio::test]
async fn onebot_and_reminders_do_not_inherit_privileged_tools_or_history() {
    let dir = tempfile::tempdir().unwrap();
    let agent = Agent::new(dir.path().into());
    let (mut cfg, server) = server(vec![
        answer("<think>internal</think>hello [wink]"),
        (
            200,
            json!({"choices":[{"message":{"content":"take a break"}}],
            "usage":{"prompt_tokens":9,"completion_tokens":3}}),
        ),
    ])
    .await;
    cfg["mcp_enabled"] = json!(true);
    let response = agent
        .external(
            &cfg,
            "anon",
            &json!({"sender_name":"sender","text":"question",
        "secret":"private-conversation"}),
            "visible-context",
        )
        .await
        .unwrap();
    assert_eq!(response.text, "hello");
    assert_eq!(response.actions, ["wink"]);
    assert_eq!(response.reasoning, "internal");
    assert_eq!(response.usage["estimated"], true);
    let context = json!({"character":"anon","care_policy":{"tone_hint":"gentle","reason":"break"}});
    let reminder = agent
        .reminder(&cfg, &context, "test", "friend", "test-instruction")
        .await
        .unwrap();
    assert_eq!(reminder.usage["total_tokens"], 12);
    let requests = server.await.unwrap();
    for request in &requests {
        assert_eq!(request.path, "POST /v1/chat/completions HTTP/1.1");
        assert_eq!(request.body["stream"], false);
        assert!(request.body.get("tools").is_none());
        assert!(!request.body.to_string().contains("private-conversation"));
        assert_eq!(request.body["messages"].as_array().unwrap().len(), 2);
    }
    assert_eq!(requests[0].auth, "Bearer local-test-key");
    assert_eq!(
        requests[0].body["messages"][1]["content"],
        "sender：question\n\n【最近外部聊天上下文】\nvisible-context"
    );
    assert_eq!(requests[1].auth, "Bearer aux-test-key");
    let payload: Value =
        serde_json::from_str(requests[1].body["messages"][1]["content"].as_str().unwrap()).unwrap();
    assert_eq!(payload["relationship_context"], "friend");
    assert_eq!(payload["care_policy"]["tone_hint"], "gentle");
    assert!(requests[1].body["messages"][0]["content"]
        .as_str()
        .unwrap()
        .ends_with("test-instruction"));
}

const IMAGE: &str = "data:image/png;base64,dGVzdA==";

#[tokio::test]
async fn screen_summary_boundary_and_per_write_consent() {
    let dir = tempfile::tempdir().unwrap();
    let agent = Agent::new(dir.path().into());
    let (mut cfg, server) = server(vec![
        answer("observation"),
        answer("respond"),
        answer("direct"),
    ])
    .await;
    cfg["screen_awareness_model_mode"] = json!("aux");
    cfg["screen_application_context"] =
        json!({"foreground_title":"hidden-title","process_name":"editor"});
    let calls = Mutex::new(Vec::new());
    let response = agent
        .screen(&cfg, "anon", "friend", "direction", IMAGE, |stage| {
            calls.lock().unwrap().push(stage);
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(response.text, "respond");
    let stages = calls.into_inner().unwrap();
    assert!(stages.starts_with(&["aux", "aux"]));
    assert!(stages.ends_with(&["main", "main"]));
    let dispatched: Vec<_> = stages
        .windows(2)
        .filter(|s| s[1] == "dispatch")
        .map(|s| s[0])
        .collect();
    assert_eq!(dispatched, ["aux", "main"]);
    cfg["screen_awareness_model_mode"] = json!("main");
    assert_eq!(
        agent
            .screen(&cfg, "anon", "", "", IMAGE, |stage| {
                assert!(matches!(stage, "main" | "dispatch"));
                Ok(())
            })
            .await
            .unwrap()
            .text,
        "direct"
    );
    let requests = server.await.unwrap();
    for request in &requests {
        assert!(!request.body.to_string().contains("hidden-title"));
        assert!(request.body.get("tools").is_none());
        assert!(request.body.get("thinking").is_none());
    }
    assert_eq!(requests[0].body["model"], "aux");
    assert!(requests[0].body.to_string().contains(IMAGE));
    assert_eq!(requests[1].body["model"], "standard");
    let main = requests[1].body.to_string();
    assert!(main.contains("observation") && main.contains("editor") && !main.contains(IMAGE));
    assert!(requests[2].body.to_string().contains(IMAGE));
}

#[tokio::test]
async fn no_vision_revoke_and_redirect_stop_the_round() {
    let dir = tempfile::tempdir().unwrap();
    let agent = Agent::new(dir.path().into());
    let (mut cfg, server) = server(vec![
        answer("NOT_USED"),
        answer("```text\nNO_VISION\n```"),
        (302, json!({})),
    ])
    .await;
    cfg["screen_awareness_model_mode"] = json!("aux");
    let err = agent
        .screen(&cfg, "anon", "", "", IMAGE, |stage| {
            if stage == "main" {
                Err("revoked".into())
            } else {
                Ok(())
            }
        })
        .await
        .unwrap_err();
    assert_eq!(err, "revoked");
    let err = agent
        .screen(&cfg, "anon", "", "", IMAGE, |_| Ok(()))
        .await
        .unwrap_err();
    assert_eq!(err, "vision_unavailable");
    let err = agent
        .screen(&cfg, "anon", "", "", IMAGE, |_| Ok(()))
        .await
        .unwrap_err();
    assert_eq!(err, "HTTP 302 (provider)");
    for request in server.await.unwrap() {
        assert_eq!(request.body["model"], "aux");
    }
}

#[tokio::test]
async fn screen_result_redirect_preserves_origin_and_authorization_without_reposting() {
    let dir = tempfile::tempdir().unwrap();
    let agent = Agent::new(dir.path().into());
    for status in [301, 302, 303] {
        let (cfg, task) = server(vec![
            (status, json!({"location":"/done?id=5#discard"})),
            answer("NO_SPEAK"),
        ])
        .await;
        let count = AtomicUsize::new(0);
        let reply = agent
            .screen(&cfg, "anon", "", "", IMAGE, |stage| {
                if stage == "dispatch" {
                    count.fetch_add(1, Ordering::Relaxed);
                }
                Ok(())
            })
            .await
            .unwrap();
        assert_eq!(reply.text, "NO_SPEAK");
        assert_eq!(count.load(Ordering::Relaxed), 1);
        let requests = task.await.unwrap();
        assert!(requests[0].path.starts_with("POST "));
        assert!(requests[0].body.to_string().contains(IMAGE));
        assert_eq!(requests[1].path, "GET /done?id=5 HTTP/1.1");
        assert_eq!(requests[1].body, Value::Null);
        assert_eq!(requests[1].auth, "Bearer local-test-key");
    }
}

#[tokio::test]
async fn screen_rejects_origin_changes_replays_and_redirects_after_revocation() {
    let dir = tempfile::tempdir().unwrap();
    let agent = Agent::new(dir.path().into());
    for (status, location) in [
        (302, "http://127.0.0.1:1/other"),
        (302, "https://127.0.0.1:$port/other"),
        (302, "//localhost:$port/other"),
        (302, "http://user@127.0.0.1:$port/other"),
        (302, "ftp://127.0.0.1:$port/file"),
        (307, "/replay"),
        (308, "/replay"),
    ] {
        let (cfg, task) = server(vec![(status, json!({"location":location}))]).await;
        let err = agent
            .screen(&cfg, "anon", "", "", IMAGE, |_| Ok(()))
            .await
            .unwrap_err();
        assert_eq!(err, format!("HTTP {status} (provider)"));
        assert_eq!(task.await.unwrap().len(), 1);
    }
    for reason in ["disabled", "cancelled", "timeout"] {
        let flag = Arc::new(AtomicBool::new(false));
        let (cfg, task) =
            server_with_revocation(vec![(302, json!({"location":"/done"}))], Some(flag.clone()))
                .await;
        let err = agent
            .screen(&cfg, "anon", "", "", IMAGE, |_| {
                if flag.load(Ordering::Acquire) {
                    Err(reason.into())
                } else {
                    Ok(())
                }
            })
            .await
            .unwrap_err();
        assert_eq!(err, reason);
        assert_eq!(task.await.unwrap().len(), 1);
    }
}

#[test]
fn persona_cache_is_versioned_and_cannot_escape_the_catalog() {
    let root = tempfile::tempdir().unwrap();
    let dir = root.path().join("characters").join("Test");
    fs::create_dir_all(&dir).unwrap();
    fs::write(
        root.path().join("outfit.json"),
        r#"{"characters":{"c":{"display":"Test"},"other":{"display":"../.."}}}"#,
    )
    .unwrap();
    fs::write(dir.join("b.md"), "note\r\n").unwrap();
    fs::write(dir.join("a.md"), "first").unwrap();
    let store = PromptStore::new(root.path().into());
    let before = store.markdown("c");
    assert_eq!(&*before, "first\n\nnote\n");
    assert!(Arc::ptr_eq(&before, &store.markdown("c")));
    fs::write(dir.join("b.md"), "changed").unwrap();
    assert_eq!(&*store.markdown("c"), "first\n\nchanged");
    assert!(store.markdown("other").is_empty());
    assert!(store.markdown_by_name("c", "..\\..").is_empty());
}
