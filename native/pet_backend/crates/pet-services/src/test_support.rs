//! Hermetic host and transport fixtures. All sockets bind loopback, all files
//! live in a temporary directory. Model replies are provided by the test.
use crate::{context::Context, Event};
use serde_json::{json, Value};
use std::{
    sync::{atomic::AtomicBool, Arc},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream},
    sync::{mpsc, watch},
    time::timeout,
};

pub struct Host {
    pub ctx: Context,
    pub settings: watch::Sender<Arc<Value>>,
    pub facts: watch::Sender<Arc<Value>>,
    pub events: mpsc::Receiver<Event>,
    _dir: tempfile::TempDir,
}
impl Host {
    pub fn new(cfg: Value, desktop: Value) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let (settings, config) = watch::channel(Arc::new(cfg));
        let (facts, state) = watch::channel(Arc::new(desktop));
        let (tx, events) = mpsc::channel(128);
        let ctx = Context::new(
            dir.path().into(),
            dir.path().into(),
            config,
            state,
            move |e| tx.try_send(e).is_ok(),
            Arc::new(AtomicBool::new(false)),
        );
        Self {
            ctx,
            settings,
            facts,
            events,
            _dir: dir,
        }
    }
    pub async fn event(&mut self) -> Event {
        timeout(Duration::from_secs(5), self.events.recv())
            .await
            .unwrap()
            .unwrap()
    }
    pub fn patch(&self, expected: &Value, changes: &Value) -> bool {
        self.settings.send_if_modified(|cfg| {
            if !expected
                .as_object()
                .unwrap()
                .iter()
                .all(|(k, v)| cfg[k] == *v)
            {
                return false;
            }
            let value = Arc::make_mut(cfg);
            for (k, v) in changes.as_object().unwrap() {
                value[k] = v.clone();
            }
            true
        })
    }
}

pub struct Model(pub TcpListener);
impl Model {
    pub async fn bind() -> Self {
        Self(TcpListener::bind("127.0.0.1:0").await.unwrap())
    }
    pub fn url(&self) -> String {
        format!("http://{}/v1", self.0.local_addr().unwrap())
    }
    pub async fn request(&self) -> Request {
        let (stream, _) = timeout(Duration::from_secs(5), self.0.accept())
            .await
            .unwrap()
            .unwrap();
        let mut reader = BufReader::new(stream);
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        let mut len = 0;
        let mut authorization = String::new();
        loop {
            line.clear();
            assert_ne!(reader.read_line(&mut line).await.unwrap(), 0);
            if line == "\r\n" {
                break;
            }
            let (key, v) = line.split_once(':').unwrap();
            if key.eq_ignore_ascii_case("Content-Length") {
                len = v.trim().parse().unwrap();
            }
            if key.eq_ignore_ascii_case("Authorization") {
                authorization = v.trim().to_owned();
            }
        }
        assert!(len <= 1 << 20);
        let mut bytes = vec![0; len];
        reader.read_exact(&mut bytes).await.unwrap();
        Request {
            socket: reader.into_inner(),
            data: String::from_utf8(bytes).unwrap(),
            authorization,
        }
    }
}

pub struct Request {
    pub socket: TcpStream,
    pub data: String,
    pub authorization: String,
}
impl Request {
    pub async fn reject(mut self) {
        let body = r#"{"error":"private provider detail"}"#;
        let response=format!("HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",body.len(),body);
        self.socket.write_all(response.as_bytes()).await.unwrap();
    }
    pub async fn answer(mut self, message: &str) {
        let body =
            json!({"choices":[{"message":{"role":"assistant","content":message}}]}).to_string();
        let response=format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",body.len(),body);
        self.socket.write_all(response.as_bytes()).await.unwrap();
    }
    pub async fn disconnected(mut self) {
        let mut buf = [0; 1];
        let result = timeout(Duration::from_secs(4), self.socket.read(&mut buf))
            .await
            .unwrap();
        match result {
            Ok(bytes) => assert_eq!(bytes, 0),
            Err(e) => assert!(matches!(
                e.kind(),
                std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::ConnectionAborted
            )),
        }
    }
}
