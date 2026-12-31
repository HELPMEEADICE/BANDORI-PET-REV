//! All traffic terminates at a synthetic local proxy. A separate invocation
//! keeps proxy and TLS trust variables private to this single test process.
use super::*;
use std::{fs, process::Command};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    net::TcpListener,
    time::timeout,
};
use tokio_rustls::{
    rustls::{pki_types::PrivatePkcs8KeyDer, ServerConfig},
    TlsAcceptor,
};

const CHILD: &str = "BANDORI_TEST_ISOLATED_SCREEN_PROXY";
const LIMIT: Duration = Duration::from_secs(4);

fn synthetic(url: String) -> Host {
    Host::new(
        json!({"screen_awareness_enabled":true,"screen_awareness_max_screenshot_width":1920,
        "llm_api_url":url,"llm_api_key":"private-model-key","llm_model_id":"sample",
        "character":"one","models":[{"character":"one"}]}),
        json!({"pets":[{"visible":true,"character":"one","instance":"one-1",
            "position":{"instance":"one-1","w":22,"h":32}}]}),
    )
}

async fn headers(input: &mut (impl AsyncRead + Unpin)) -> String {
    let mut out = vec![];
    loop {
        out.push(input.read_u8().await.unwrap());
        if out.ends_with(b"\r\n\r\n") {
            break;
        }
        assert!(out.len() < 32 * 1024);
    }
    String::from_utf8(out).unwrap()
}

async fn receive(stream: &mut (impl AsyncRead + AsyncWrite + Unpin), secure: bool) {
    let head = headers(stream).await;
    if secure {
        assert!(head.starts_with("POST /v1/chat/completions HTTP/1.1"));
    } else {
        assert!(head.starts_with("POST http://model.invalid/v1/chat/completions HTTP/1.1"));
    }
    assert!(head
        .to_ascii_lowercase()
        .contains("authorization: bearer private-model-key"));
    let bytes = head
        .lines()
        .find_map(|line| {
            line.split_once(':')
                .filter(|(k, _)| k.eq_ignore_ascii_case("Content-Length"))
                .map(|(_, v)| v.trim().parse::<usize>().unwrap())
        })
        .unwrap();
    assert!(bytes < 1024 * 1024);
    let mut body = vec![0u8; bytes];
    stream.read_exact(&mut body).await.unwrap();
    let data: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(data["model"], "sample");
    assert!(data.to_string().contains("data:image"));
}

async fn reply(stream: &mut (impl AsyncWrite + Unpin), phase: &str) {
    if phase == "body" {
        stream
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\n{")
            .await
            .unwrap();
    } else if phase == "success" {
        let body = r#"{"choices":[{"message":{"role":"assistant","content":"NO_SPEAK"}}]}"#;
        let response=format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",body.len(),body);
        stream.write_all(response.as_bytes()).await.unwrap();
    }
    stream.flush().await.unwrap();
}

async fn scenario(proxy: &TcpListener, tls: &TlsAcceptor, secure: bool, phase: &str, cancel: bool) {
    let scheme = if secure { "https" } else { "http" };
    let host = synthetic(format!("{scheme}://model.invalid/v1"));
    let (_manual, requests) = mpsc::channel(1);
    let (resume, generation) = watch::channel(0);
    let mut supervisor = create(host.ctx.clone(), requests, generation, FIXTURE);
    let delayed = matches!(phase, "tls" | "body" | "headers");
    let budget = if delayed && !cancel {
        Duration::from_millis(850)
    } else {
        LIMIT
    };
    let round = Arc::new(Round::new(
        &host.ctx,
        true,
        1,
        Instant::now() + budget,
        FIXTURE,
    ));
    let observe = round.clone();
    let client = tokio::spawn(async move { supervisor.execute(round).await });
    let mut stream = proxy.accept().await.unwrap().0;
    let mut secure_stream = None;
    if secure {
        let tunnel = headers(&mut stream).await;
        assert!(tunnel.starts_with("CONNECT model.invalid:443 HTTP/1.1"));
        assert!(!tunnel.contains("private-model-key"));
        assert!(!tunnel.contains("data:image"));
        if phase == "deny" {
            stream
                .write_all(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                .await
                .unwrap();
        } else {
            stream
                .write_all(b"HTTP/1.1 200 Connection established\r\n\r\n")
                .await
                .unwrap();
            if phase == "tls" {
                let mut offered = [0; 1];
                stream.peek(&mut offered).await.unwrap();
                assert_eq!(offered, [22]);
            } else {
                let mut connection = tls.accept(&mut stream).await.unwrap();
                receive(&mut connection, true).await;
                reply(&mut connection, phase).await;
                secure_stream = Some(connection);
            }
        }
    } else {
        receive(&mut stream, false).await;
        reply(&mut stream, phase).await;
    }
    if delayed && cancel {
        resume.send(1).unwrap();
    }
    let expected = if delayed {
        if cancel {
            "cancelled"
        } else {
            "timeout"
        }
    } else if phase == "deny" {
        "main_failed"
    } else {
        "no_speak"
    };
    assert_eq!(client.await.unwrap(), Err(expected), "{scheme} {phase}");
    assert_eq!(
        observe.attempt.get().is_some(),
        !matches!(phase, "tls" | "deny")
    );
    // Keep both the underlying socket and any established TLS connection open
    // until the service has proven it can finish independently of the peer.
    drop(secure_stream);
    drop(stream);
}

async fn exercise(port: u16) {
    let proxy = TcpListener::bind(("127.0.0.1", port)).await.unwrap();
    let generated = rcgen::generate_simple_self_signed(vec!["model.invalid".into()]).unwrap();
    let mut cert = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(std::env::var_os("SSL_CERT_FILE").unwrap())
        .unwrap();
    std::io::Write::write_all(&mut cert, generated.cert.pem().as_bytes()).unwrap();
    drop(cert);
    let config = ServerConfig::builder_with_provider(crate::companion::test_provider())
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(
            vec![generated.cert.der().clone()],
            PrivatePkcs8KeyDer::from(generated.signing_key.serialize_der()).into(),
        )
        .unwrap();
    let tls = TlsAcceptor::from(Arc::new(config));
    for secure in [false, true] {
        for phase in ["success", "deny", "headers", "body", "tls"] {
            if !secure && matches!(phase, "tls" | "deny") {
                continue;
            }
            timeout(
                Duration::from_secs(6),
                scenario(&proxy, &tls, secure, phase, false),
            )
            .await
            .unwrap();
            if matches!(phase, "headers" | "body" | "tls") {
                timeout(
                    Duration::from_secs(6),
                    scenario(&proxy, &tls, secure, phase, true),
                )
                .await
                .unwrap();
            }
        }
    }
}

#[test]
fn verified_local_proxy_tls_and_slow_io_are_cancellable() {
    if let Some(port) = std::env::var_os(CHILD) {
        let port = port.to_str().unwrap().parse().unwrap();
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(exercise(port));
        return;
    }
    let root = tempfile::tempdir().unwrap();
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let proxy = format!("http://127.0.0.1:{port}");
    let status = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "screen::tests::transport::verified_local_proxy_tls_and_slow_io_are_cancellable",
        ])
        .env(CHILD, port.to_string())
        .env("SSL_CERT_FILE", root.path().join("fixture.pem"))
        .env_remove("SSL_CERT_DIR")
        .env("https_proxy", &proxy)
        .env("http_proxy", &proxy)
        .env("HTTP_PROXY", &proxy)
        .env("HTTPS_PROXY", &proxy)
        .env("no_proxy", "localhost")
        .env("NO_PROXY", "localhost")
        .env_remove("all_proxy")
        .env_remove("ALL_PROXY")
        .status()
        .unwrap();
    assert!(status.success());
}

#[test]
fn late_dns_has_no_authority_to_connect_or_write() {
    tokio::runtime::Builder::new_current_thread()
        .max_blocking_threads(2)
        .enable_all()
        .build()
        .unwrap()
        .block_on(async {
            for expected in ["timeout", "cancelled", "disabled"] {
                let model = Model::bind().await;
                let mut host = synthetic(model.url().replace("127.0.0.1", "localhost"));
                host.ctx.store.database().await.unwrap();
                let (_manual, requests) = mpsc::channel(1);
                let (resume, generation) = watch::channel(0);
                let mut supervisor = create(host.ctx.clone(), requests, generation, FIXTURE);
                let round = Arc::new(Round::new(
                    &host.ctx,
                    true,
                    1,
                    Instant::now() + Duration::from_millis(800),
                    FIXTURE,
                ));
                let observe = round.clone();
                // One slot runs the round. Hold the other slot so lookup_host on
                // localhost cannot complete until after cancellation.
                let (release, gate) = std::sync::mpsc::channel();
                let blocked =
                    tokio::task::spawn_blocking(move || gate.recv_timeout(LIMIT).unwrap());
                let worker = tokio::spawn(async move { supervisor.execute(round).await });
                await_status(&mut host, "main").await;
                match expected {
                    "cancelled" => resume.send(1).unwrap(),
                    "disabled" => host.settings.send_modify(|v| {
                        Arc::make_mut(v)["screen_awareness_enabled"] = json!(false)
                    }),
                    _ => (),
                }
                assert_eq!(
                    timeout(LIMIT, worker).await.unwrap().unwrap(),
                    Err(expected)
                );
                release.send(()).unwrap();
                blocked.await.unwrap();
                assert!(observe.attempt.get().is_none());
                assert!(timeout(Duration::from_millis(100), model.0.accept())
                    .await
                    .is_err());
            }
        });
}
