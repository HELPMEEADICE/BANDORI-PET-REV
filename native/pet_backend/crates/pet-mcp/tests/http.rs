//! Only loopback peers. Inspect actual client bytes, including the request
//! following an expired session, to catch unintended replay of tools/call.
use pet_mcp::{CancellationToken, Client, Config, Error};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;

const JSON: &str = "Content-Type: application/json\r\n";
const SSE: &str = "Content-Type: text/event-stream; charset=utf-8\r\n";

struct Server {
    listener: TcpListener,
    socket: Option<BufReader<TcpStream>>,
    headers: String,
    connections: usize,
}

impl Server {
    async fn bind() -> Self {
        Self {
            listener: TcpListener::bind("127.0.0.1:0").await.unwrap(),
            socket: None,
            headers: String::new(),
            connections: 0,
        }
    }

    fn url(&self) -> String {
        format!("http://{}/mcp", self.listener.local_addr().unwrap())
    }

    fn client(&self) -> Client {
        let config: Config = serde_json::from_value(json!({
            "transport":"http", "url":self.url(), "timeout_seconds":1,
            "headers":{"X-Test":"custom"}, "authorization":"dummy-key"
        }))
        .unwrap();
        Client::new(config)
    }

    fn header(&self, key: &str) -> Option<&str> {
        self.headers
            .lines()
            .filter_map(|line| line.split_once(':'))
            .find(|(name, _)| name.eq_ignore_ascii_case(key))
            .map(|(_, value)| value.trim())
    }

    async fn receive(&mut self, method: &str) -> Value {
        timeout(Duration::from_secs(4), async {
            loop {
                if self.socket.is_none() {
                    self.socket = Some(BufReader::new(self.listener.accept().await.unwrap().0));
                    self.connections += 1;
                }
                let stream = self.socket.as_mut().unwrap();
                self.headers.clear();
                if stream.read_line(&mut self.headers).await.unwrap_or(0) == 0 {
                    self.socket = None;
                    continue;
                }
                assert_eq!(self.headers, "POST /mcp HTTP/1.1\r\n");
                while !self.headers.ends_with("\r\n\r\n") {
                    assert!(self.headers.len() < 16384);
                    assert!(stream.read_line(&mut self.headers).await.unwrap() > 0);
                }
                let len = self
                    .header("content-length")
                    .unwrap()
                    .parse::<usize>()
                    .unwrap();
                assert!(len < 1048576);
                let mut body = vec![0; len];
                self.socket
                    .as_mut()
                    .unwrap()
                    .read_exact(&mut body)
                    .await
                    .unwrap();
                let msg: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(msg["jsonrpc"], "2.0");
                assert_eq!(msg["method"], method);
                assert_eq!(self.header("authorization"), Some("Bearer dummy-key"));
                assert_eq!(self.header("x-test"), Some("custom"));
                return msg;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("missing {method} request"))
    }

    async fn send(&mut self, status: u16, headers: &str, body: &str) {
        let response = format!(
            "HTTP/1.1 {status} test\r\n{headers}Content-Length: {}\r\n\r\n{body}",
            body.len()
        );
        self.socket
            .as_mut()
            .unwrap()
            .write_all(response.as_bytes())
            .await
            .unwrap();
    }

    async fn handshake(&mut self, session: &str) {
        let init = self.receive("initialize").await;
        assert!(self.header("mcp-session-id").is_none());
        assert_eq!(init["params"]["protocolVersion"], "2025-06-18");
        let body = json!({"jsonrpc":"2.0","id":init["id"],
            "result":{"protocolVersion":"2025-03-26", "capabilities":{"tools":{}}}});
        self.send(
            200,
            &format!("{JSON}Mcp-Session-Id: {session}\r\n"),
            &body.to_string(),
        )
        .await;
        let ready = self.receive("notifications/initialized").await;
        assert!(ready.get("id").is_none());
        assert_eq!(self.header("mcp-session-id"), Some(session));
        assert_eq!(self.header("mcp-protocol-version"), Some("2025-03-26"));
        self.send(202, "", "").await;
    }

    async fn list_page(&mut self, result: Value) {
        let msg = self.receive("tools/list").await;
        self.send(
            200,
            JSON,
            &json!({"jsonrpc":"2.0","id":msg["id"],"result":result}).to_string(),
        )
        .await;
    }
}

async fn list(client: &Client) -> Result<Value, Error> {
    client
        .request("tools/list", json!({}), &CancellationToken::new())
        .await
}

async fn call(client: &Client, cancel: &CancellationToken) -> Result<Value, Error> {
    client
        .request(
            "tools/call",
            json!({"name":"echo","arguments":{"text":"中文 日本語🐾"}}),
            cancel,
        )
        .await
}

#[tokio::test]
async fn handshake_pagination_keep_alive_and_sse() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("first").await;
        server
            .list_page(json!({"tools":[{"name":"a"}],"nextCursor":"more"}))
            .await;
        let msg = server.receive("tools/list").await;
        assert_eq!(msg["params"]["cursor"], "more");
        assert_eq!(server.header("mcp-session-id"), Some("first"));
        assert_eq!(server.header("mcp-protocol-version"), Some("2025-03-26"));
        let data = format!(
            ":heartbeat\r\n\r\ndata: {{\"method\":\"notifications/progress\"}}\n\ndata: {{\"id\":-1,\"result\":{{}}}}\n\ndata: {{\"jsonrpc\":\"2.0\",\"id\":{},\ndata: \"result\":{{\"tools\":[{{\"name\":\"b\"}}]}}}}\n\n",
            msg["id"]
        );
        server.send(200, SSE, &data).await;
    });
    assert_eq!(result.unwrap()["tools"], json!([{"name":"a"},{"name":"b"}]));
    assert_eq!(server.connections, 1);
    client.close().await;
}

#[tokio::test]
async fn expired_session_refreshes_list_without_replaying_calls() {
    let mut server = Server::bind().await;
    let client = server.client();
    let cancel = CancellationToken::new();
    let (result, ()) = tokio::join!(call(&client, &cancel), async {
        server.handshake("a").await;
        let msg = server.receive("tools/call").await;
        assert_eq!(msg["params"]["arguments"]["text"], "中文 日本語🐾");
        server.send(404, "", "expired").await;
    });
    assert!(matches!(result, Err(Error::Http(404))));
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("b").await;
        server.receive("tools/list").await;
        server.send(404, "", "expired").await;
        server.handshake("c").await;
        server.list_page(json!({"tools":[]})).await;
    });
    assert_eq!(result.unwrap()["tools"], json!([]));
    client.close().await;
}

#[tokio::test]
async fn response_sniffing_and_rpc_error_data() {
    let mut server = Server::bind().await;
    let client = server.client();
    let cancel = CancellationToken::new();
    let rpc = json!({"code":-32601,"message":"missing","data":{"key":"value"}});
    for (i, headers) in ["", "Content-Type: text/plain\r\n", JSON]
        .iter()
        .enumerate()
    {
        let (result, ()) = tokio::join!(call(&client, &cancel), async {
            if i == 0 {
                server.handshake("abc").await;
            }
            let msg = server.receive("tools/call").await;
            let payload = json!({"jsonrpc":"2.0","id":msg["id"],"error":rpc});
            let body = if i == 1 {
                format!("data: {payload}\n\n")
            } else {
                payload.to_string()
            };
            server.send(200, headers, &body).await;
        });
        assert!(matches!(result,Err(Error::Rpc(e)) if e == rpc));
    }
    client.close().await;
}

#[tokio::test]
async fn errors_do_not_expose_headers_or_response_body_and_redirects_are_disabled() {
    let target = Server::bind().await;
    for code in [307, 400, 401, 403, 429, 500, 503] {
        let mut server = Server::bind().await;
        let client = server.client();
        let (result, ()) = tokio::join!(list(&client), async {
            server.receive("initialize").await;
            server
                .send(
                    code,
                    &format!("Location: {}\r\n", target.url()),
                    "dummy-secret",
                )
                .await;
        });
        let error = result.unwrap_err();
        assert!(matches!(error, Error::Http(status) if status == code));
        assert!(!error.to_string().contains("dummy"));
        client.close().await;
    }
    assert!(timeout(Duration::from_millis(50), target.listener.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn rejects_invalid_mismatched_and_empty_responses() {
    for (status, headers, body) in [
        (200, JSON, "not JSON"),
        (200, JSON, r#"{"jsonrpc":"2.0","id":-99,"result":{}}"#),
        (200, SSE, "data: {\"id\":"),
        (200, JSON, ""),
        (202, "", ""),
        (204, "", ""),
    ] {
        let mut server = Server::bind().await;
        let client = server.client();
        let (result, ()) = tokio::join!(list(&client), async {
            server.receive("initialize").await;
            server.send(status, headers, body).await;
        });
        assert!(matches!(result, Err(Error::Protocol(_))), "{result:?}");
        client.close().await;
    }
}

#[tokio::test]
async fn cancellation_and_timeout_after_partial_response() {
    for user_cancel in [false, true] {
        let mut server = Server::bind().await;
        let client = server.client();
        let cancel = CancellationToken::new();
        let (result, ()) = tokio::join!(call(&client, &cancel), async {
            server.handshake("cancel-session").await;
            let msg = server.receive("tools/call").await;
            let mut held = server.socket.take().unwrap();
            held.write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: {\"id\":",
            )
            .await
            .unwrap();
            if user_cancel {
                tokio::time::sleep(Duration::from_millis(25)).await;
                cancel.cancel();
            }
            let notice = server.receive("notifications/cancelled").await;
            assert_eq!(notice["params"]["requestId"], msg["id"]);
            assert_eq!(server.header("mcp-session-id"), Some("cancel-session"));
            server.send(202, "", "").await;
        });
        if user_cancel {
            assert!(matches!(result, Err(Error::Cancelled)));
        } else {
            assert!(matches!(result, Err(Error::Timeout(_))));
        }
        client.close().await;
    }
}

#[tokio::test]
async fn response_size_checked_before_waiting_for_body() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.receive("initialize").await;
        server.socket.as_mut().unwrap().write_all(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 67108865\r\n\r\n"
        ).await.unwrap();
    });
    assert!(matches!(result, Err(Error::Protocol(_))), "{result:?}");
    client.close().await;
}

#[tokio::test]
async fn sse_finishes_on_matching_response_without_eof() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("events").await;
        let msg = server.receive("tools/list").await;
        let body = json!({"jsonrpc":"2.0","id":msg["id"],"result":{"tools":[{"name":"🐾"}]}});
        let stream = server.socket.as_mut().unwrap();
        stream
            .write_all(format!("HTTP/1.1 200 OK\r\n{SSE}\r\n").as_bytes())
            .await
            .unwrap();
        for byte in format!("data: {body}\r\r").bytes() {
            stream.write_all(&[byte]).await.unwrap();
            tokio::task::yield_now().await;
        }
        // Socket intentionally held open until after the client returns.
    });
    assert_eq!(result.unwrap()["tools"][0]["name"], "🐾");
    client.close().await;
}

#[tokio::test]
async fn invalid_headers_fail_before_connecting() {
    let server = Server::bind().await;
    let client = Client::new(
        serde_json::from_value(json!({
            "transport":"http","url":server.url(),"timeout_seconds":1,
            "headers":{"X-Test":"dummy-key\r\nInjected: yes"}
        }))
        .unwrap(),
    );
    let err = list(&client).await.unwrap_err();
    assert!(matches!(err, Error::Protocol(_)));
    assert!(!err.to_string().contains("dummy"));
    assert!(timeout(Duration::from_millis(50), server.listener.accept())
        .await
        .is_err());
    client.close().await;
}

#[tokio::test]
async fn malformed_tool_page_returns_protocol_error() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("bad-page").await;
        server.list_page(json!([])).await;
    });
    assert!(matches!(result, Err(Error::Protocol(_))));
    client.close().await;
}

#[tokio::test]
async fn close_releases_idle_tcp_connection_even_with_client_still_referenced() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("idle").await;
        server.list_page(json!({"tools":[]})).await;
    });
    assert!(result.is_ok());
    client.close().await;
    client.close().await;
    let mut byte = [0; 1];
    let result = timeout(
        Duration::from_secs(2),
        server.socket.as_mut().unwrap().read(&mut byte),
    )
    .await
    .expect("client kept the connection pool alive after close");
    assert!(
        matches!(result, Ok(0))
            || result.is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionReset)
    );
    assert!(matches!(list(&client).await, Err(Error::Closed)));
}

#[tokio::test]
async fn stale_cursor_and_partial_results_never_cross_session_boundaries() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        server.handshake("old").await;
        server
            .list_page(json!({"tools":[{"name":"old"}], "nextCursor":"stale"}))
            .await;
        let stale = server.receive("tools/list").await;
        assert_eq!(stale["params"]["cursor"], "stale");
        server.send(404, "", "expired").await;
        server.handshake("new").await;
        let fresh = server.receive("tools/list").await;
        assert_eq!(fresh["params"], json!({}));
        let response =
            json!({"jsonrpc":"2.0","id":fresh["id"],"result":{"tools":[{"name":"new"}]}});
        server.send(200, JSON, &response.to_string()).await;
    });
    assert_eq!(result.unwrap()["tools"], json!([{"name":"new"}]));
    client.close().await;
}

#[tokio::test]
async fn concurrent_calls_share_one_handshake_and_complete_out_of_order() {
    let mut server = Server::bind().await;
    let client = server.client();
    let cancel = CancellationToken::new();
    let call = |n: usize| {
        client.request(
            "tools/call",
            json!({"name":"echo","arguments":{"n":n}}),
            &cancel,
        )
    };
    let (responses, ()) = tokio::join!(
        async { tokio::join!(call(0), call(1), call(2), call(3), call(4)) },
        async {
            server.handshake("shared").await;
            let mut requests = Vec::new();
            for _ in 0..5 {
                let message = server.receive("tools/call").await;
                assert_eq!(server.header("mcp-session-id"), Some("shared"));
                requests.push((message, server.socket.take()));
            }
            for (message, socket) in requests.into_iter().rev() {
                server.socket = socket;
                let response = json!({"jsonrpc":"2.0","id":message["id"],
                    "result":{"n":message["params"]["arguments"]["n"]}});
                server.send(200, JSON, &response.to_string()).await;
            }
        }
    );
    for (i, result) in [
        responses.0,
        responses.1,
        responses.2,
        responses.3,
        responses.4,
    ]
    .into_iter()
    .enumerate()
    {
        assert_eq!(result.unwrap()["n"], i);
    }
    client.close().await;
}

#[tokio::test]
async fn rejects_unsupported_or_credentialed_urls_and_reserved_headers() {
    let server = Server::bind().await;
    for mut config in [
        json!({"url":"file:///tmp/mcp"}),
        json!({"url":"http://user:dummy-key@127.0.0.1:1/"}),
        json!({"url":server.url(),"headers":{"HOST":"other.invalid"}}),
        json!({"url":server.url(),"headers":{"MCP-Session-Id":"dummy-key"}}),
        json!({"url":server.url(),"headers":{"a":"x","A":"y"}}),
    ] {
        config["transport"] = json!("http");
        config["timeout_seconds"] = json!(1);
        let client = Client::new(serde_json::from_value(config).unwrap());
        let err = list(&client).await.unwrap_err();
        assert!(matches!(err, Error::Protocol(_)));
        assert!(!err.to_string().contains("dummy"));
        client.close().await;
    }
    assert!(timeout(Duration::from_millis(50), server.listener.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn repeated_session_expiry_stops_after_one_refresh() {
    let mut server = Server::bind().await;
    let client = server.client();
    let (result, ()) = tokio::join!(list(&client), async {
        for session in ["first", "second"] {
            server.handshake(session).await;
            server.receive("tools/list").await;
            server.send(404, "", "expired").await;
        }
    });
    assert!(matches!(result, Err(Error::Http(404))));
    client.close().await;
}
