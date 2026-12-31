//! HTTP integration uses real loopback sockets and a fresh on-disk SQLite DB.
use pet_services::{Event, Services};
use serde_json::{json, Value};
use std::{
    io::{Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver},
        Arc,
    },
    time::{Duration, Instant},
};
use tempfile::TempDir;

struct Endpoint {
    dir: TempDir,
    service: Services,
    events: Receiver<Event>,
    addr: SocketAddr,
    cfg: Value,
    reject: Arc<AtomicBool>,
}

impl Endpoint {
    fn new(mut cfg: Value, key: &str) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let addr = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .unwrap()
            .local_addr()
            .unwrap();
        cfg[key] = json!(addr.port());
        let (tx, events) = mpsc::sync_channel(32);
        let reject = Arc::new(AtomicBool::new(false));
        let rejected = reject.clone();
        let service = Services::start(
            dir.path().into(),
            dir.path().into(),
            cfg.clone(),
            move |e| {
                if matches!(e, Event::ScreenStatus(_)) {
                    return true;
                }
                !rejected.load(Ordering::Acquire) && tx.try_send(e).is_ok()
            },
        )
        .unwrap();
        Self {
            dir,
            service,
            events,
            addr,
            cfg,
            reject,
        }
    }
    fn socket(&self) -> TcpStream {
        let timeout = Instant::now() + Duration::from_secs(4);
        loop {
            if let Ok(socket) = TcpStream::connect_timeout(&self.addr, Duration::from_millis(100)) {
                socket
                    .set_read_timeout(Some(Duration::from_secs(8)))
                    .unwrap();
                return socket;
            }
            assert!(Instant::now() < timeout, "listener did not become ready");
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    fn request(
        &self,
        method: &str,
        route: &str,
        headers: &str,
        body: &str,
        expected: u16,
    ) -> Value {
        let mut stream = self.socket();
        write!(&mut stream, "{method} {route} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n{body}", body.len()).unwrap();
        let mut data = String::new();
        stream.read_to_string(&mut data).unwrap();
        let (headers, body) = data.split_once("\r\n\r\n").unwrap();
        assert!(
            headers.starts_with(&format!("HTTP/1.1 {expected} ")),
            "{headers}"
        );
        assert!(headers
            .to_ascii_lowercase()
            .contains("access-control-allow-origin: http://127.0.0.1"));
        if expected == 204 {
            assert_eq!(body, "");
            return Value::Null;
        }
        serde_json::from_str(body).unwrap()
    }
    fn broadcast(&self) -> String {
        let Event::Broadcast(line, permit) =
            self.events.recv_timeout(Duration::from_secs(2)).unwrap()
        else {
            panic!("expected a broadcast")
        };
        assert!(permit.valid());
        line
    }
}

#[test]
fn endpoint_rotation_invalidates_authenticated_events_already_queued_for_the_host() {
    let server = Endpoint::new(
        json!({"ai_status_port_enabled":true,"ai_status_token":"fixture"}),
        "ai_status_port",
    );
    server.request(
        "POST",
        "/ai-event?token=fixture",
        "",
        r#"{"text":"old"}"#,
        200,
    );
    let mut rotated = server.cfg.clone();
    rotated["ai_status_token"] = json!("replaced");
    server.service.reload(rotated);
    server.service.reload(server.cfg.clone());
    let Event::Broadcast(line, permit) =
        server.events.recv_timeout(Duration::from_secs(2)).unwrap()
    else {
        panic!("missing event");
    };
    assert!(line.contains("old"));
    assert!(!permit.valid());
    server.request(
        "POST",
        "/ai-event?token=fixture",
        "",
        r#"{"text":"new"}"#,
        200,
    );
    assert!(server.broadcast().contains("new"));
}

#[test]
fn ai_token_cors_bounded_input_and_shutdown() {
    let mut server = Endpoint::new(
        json!({"ai_status_port_enabled":true,"ai_status_token":"test+token"}),
        "ai_status_port",
    );
    assert_eq!(
        server.request("GET", "/health", "", "", 200)["service"],
        "BandoriPet AI status port"
    );
    server.request("OPTIONS", "/ai-events", "", "", 204);
    server.request("POST", "/ai-event", "", "{}", 401);
    server.request("POST", "/ai-event?token=test+token", "", "{}", 401);
    server.request("POST", "/ai-event?token=test%2Btoken", "", "{}", 200);
    assert_eq!(server.broadcast(), "AI_EVENT\t{}");
    server.request(
        "POST",
        "/ai-events",
        "X-Bandori-Token: test+token\r\n",
        "[]",
        400,
    );
    server.request(
        "POST",
        "/ai-event",
        "Authorization: Bearer test+token\r\n",
        "{",
        400,
    );
    server.request(
        "POST",
        "/ai-event",
        "Authorization: Bearer test+token\r\n",
        r#"{"text":"模拟"}"#,
        200,
    );
    assert_eq!(server.broadcast(), "AI_EVENT\t{\"text\":\"模拟\"}");
    server.reject.store(true, Ordering::Release);
    server.request(
        "POST",
        "/ai-events",
        "X-Bandori-Token: test+token\r\n",
        "{}",
        500,
    );
    let mut large = server.socket();
    large.write_all(b"POST /ai-event HTTP/1.1\r\nHost: localhost\r\nX-Bandori-Token: test+token\r\nContent-Length: 1048577\r\n\r\n").unwrap();
    let mut response = String::new();
    large.read_to_string(&mut response).unwrap();
    assert!(response.starts_with("HTTP/1.1 413"));
    let mut slow = server.socket();
    slow.write_all(b"POST /ai-event HTTP/1.1\r\nHost: localhost\r\nX-Bandori-Token: test+token\r\nContent-Length: 50\r\n\r\n{").unwrap();
    std::thread::sleep(Duration::from_millis(20));
    let started = Instant::now();
    server.service.shutdown();
    server.service.shutdown();
    assert!(started.elapsed() < Duration::from_secs(2));
    assert!(TcpStream::connect_timeout(&server.addr, Duration::from_millis(50)).is_err());
    assert!(!server.dir.path().join("data.db").exists());
}

#[test]
fn stalled_request_body_times_out_on_both_endpoints() {
    let ai = Endpoint::new(
        json!({"ai_status_port_enabled":true,"ai_status_token":" keep "}),
        "ai_status_port",
    );
    let chat = Endpoint::new(
        json!({"chat_integration_enabled":true,"chat_integration_token":" keep "}),
        "chat_integration_port",
    );
    let mut readers = vec![];
    for (endpoint, route) in [(&ai, "/ai-event"), (&chat, "/chat-events")] {
        let mut socket = endpoint.socket();
        write!(&mut socket,"POST {route} HTTP/1.1\r\nHost: localhost\r\nX-Bandori-Token: keep\r\nContent-Length: 5\r\nConnection: close\r\n\r\n{{").unwrap();
        readers.push(socket);
    }
    for mut socket in readers {
        let mut output = String::new();
        socket.read_to_string(&mut output).unwrap();
        assert!(
            output.starts_with("HTTP/1.1 408"),
            "unexpected timeout response"
        );
    }
    // Existing tokens are trimmed and reused, never regenerated.
    assert!(ai.events.try_recv().is_err() && chat.events.try_recv().is_err());
}

#[test]
fn coalesced_revocation_closes_the_authenticated_body_reader_on_both_endpoints() {
    for (enabled, token, port, path) in [
        (
            "ai_status_port_enabled",
            "ai_status_token",
            "ai_status_port",
            "/ai-events",
        ),
        (
            "chat_integration_enabled",
            "chat_integration_token",
            "chat_integration_port",
            "/chat-events",
        ),
    ] {
        let endpoint = Endpoint::new(json!({(enabled):true,(token):"fixture"}), port);
        let mut stream = endpoint.socket();
        stream
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        // The 100 response proves the service already accepted, authenticated,
        // and began reading the body before revocation.
        write!(stream,"POST {path} HTTP/1.1\r\nHost: localhost\r\nX-Bandori-Token: fixture\r\nContent-Length: 16\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n").unwrap();
        let mut head = [0; 25];
        stream.read_exact(&mut head).unwrap();
        assert_eq!(&head, b"HTTP/1.1 100 Continue\r\n\r\n");
        let mut intermediate = endpoint.cfg.clone();
        intermediate[enabled] = json!(false);
        endpoint.service.reload(intermediate);
        endpoint.service.reload(endpoint.cfg.clone());
        let mut buffer = [0u8; 1];
        match stream.read(&mut buffer) {
            Ok(0) => (),
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::ConnectionAborted
                ) => {}
            other => panic!("stale reader survived: {other:?}"),
        }
        assert!(endpoint.events.try_recv().is_err());
        let payload = r#"{"text":"fresh"}"#;
        endpoint.request("POST", path, "X-Bandori-Token: fixture\r\n", payload, 200);
        let line = endpoint.broadcast();
        assert!(line.contains("fresh"));
    }
}

#[test]
fn generated_token_must_be_persisted_and_rotation_revokes_readers() {
    let mut server = Endpoint::new(json!({"ai_status_port_enabled":true}), "ai_status_port");
    let Event::Patch {
        permit,
        expected,
        changes,
        reply,
    } = server.events.recv_timeout(Duration::from_secs(2)).unwrap()
    else {
        panic!("missing token must trigger persistence")
    };
    assert!(permit.valid());
    assert_eq!(expected, json!({"ai_status_token":null}));
    let token = changes["ai_status_token"].as_str().unwrap();
    assert_eq!(token.len(), 24);
    assert!(TcpStream::connect_timeout(&server.addr, Duration::from_millis(50)).is_err());
    server.cfg["ai_status_token"] = json!(token);
    server.service.reload(server.cfg.clone());
    reply.send(true).unwrap();
    server.request(
        "POST",
        "/ai-events",
        &format!("X-Bandori-Token: {token}\r\n"),
        "{}",
        200,
    );
    assert_eq!(server.broadcast(), "AI_EVENT\t{}");
    let mut partial = server.socket();
    write!(&mut partial,"POST /ai-event HTTP/1.1\r\nHost: localhost\r\nX-Bandori-Token: {token}\r\nContent-Length: 2\r\n\r\n{{").unwrap();
    std::thread::sleep(Duration::from_millis(20));
    server.cfg["ai_status_token"] = json!("changed");
    server.service.reload(server.cfg.clone());
    let mut buffer = [0; 1];
    assert!(matches!(partial.read(&mut buffer), Ok(0) | Err(_)));
    server.request(
        "POST",
        "/ai-events",
        &format!("X-Bandori-Token: {token}\r\n"),
        "{}",
        401,
    );
    server.request(
        "POST",
        "/ai-events",
        "Authorization: Bearer changed\r\n",
        "{}",
        200,
    );
    assert_eq!(server.broadcast(), "AI_EVENT\t{}");
    assert!(server.events.try_recv().is_err());
}

#[test]
fn chat_formats_batches_delivery_and_explicit_read() {
    let server = Endpoint::new(
        json!({"chat_integration_enabled":true,"chat_integration_token":"demo"}),
        "chat_integration_port",
    );
    const CHAT: &str = "/chat-events?token=demo";
    assert_eq!(
        server.request("GET", "/chat-message", "", "", 200)["formats"][1],
        "application/x-www-form-urlencoded"
    );
    server.request("GET", "/chat-event?text=hello", "", "", 401);
    server.request("GET", "/chat-read", "", "", 401);
    let invalid = server.request("POST", CHAT, "", r#"[{"text":"first"},"invalid"]"#, 400);
    assert_eq!(invalid["error"], "event at index 1 must be an object");
    assert!(server.events.try_recv().is_err());
    let partial = server.request(
        "POST",
        CHAT,
        "",
        r#"[{"text":"A","message_id":"m"},{}]"#,
        400,
    );
    assert_eq!(partial["processed_count"], 1);
    assert_eq!(partial["failed_index"], 1);
    assert!(server.broadcast().starts_with("CHAT_EVENT\t"));
    let duplicate = server.request("POST", CHAT, "", r#"{"text":"B","message_id":"m"}"#, 200);
    assert_eq!(duplicate["result"]["duplicate"], true);
    assert_eq!(duplicate["result"]["unread"]["total_unread"], 1);
    assert!(server.events.try_recv().is_err());
    let batch = server.request("POST",CHAT,"",r#"[{"post_type":"notice"},{"post_type":"message","user_id":7,"raw_message":"[CQ:image]"}]"#,200);
    assert_eq!(batch["count"], 2);
    assert_eq!(batch["results"][0]["ignored"], true);
    assert_eq!(batch["results"][1]["overlay_delivered"], true);
    assert!(server.broadcast().contains("[图片]"));
    let plain = server.request(
        "POST",
        "/chat-messages?token=demo",
        "Content-Type: text/plain; charset=UTF-8\r\n",
        "普通消息",
        200,
    );
    assert_eq!(plain["result"]["unread"]["total_unread"], 3);
    assert!(server.broadcast().contains("普通消息"));
    server.request(
        "POST",
        CHAT,
        "Content-Type: application/x-www-form-urlencoded\r\n",
        "text=old&text=done+now",
        200,
    );
    assert!(server.broadcast().contains("done now"));
    let from_query = server.request("GET", "/chat-message?token=demo&text=final", "", "", 200);
    assert!(!from_query.to_string().contains("demo"));
    assert!(server.broadcast().contains("final"));
    let read = server.request(
        "GET",
        "/chat-read?token=demo&platform=qq&conversation_id=7",
        "",
        "",
        200,
    );
    assert_eq!(read["result"]["marked_read"], 1);
    assert!(server.broadcast().contains("\"state\":\"clear\""));
    assert_eq!(
        server.request("POST", "/chat-read?token=demo", "", "{}", 200)["result"]["marked_read"],
        4
    );
}
