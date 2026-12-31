use crate::{Decoder, Delta, Output, Result, LIMIT};
use reqwest::{header::RETRY_AFTER, redirect::Policy, Client, Response, Url};
use serde_json::Value;
use std::{
    collections::HashMap,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, OnceLock,
    },
    time::{Duration, SystemTime},
};
use tokio::{
    runtime::Runtime,
    sync::{mpsc, Semaphore},
    task::AbortHandle,
    time::{timeout, timeout_at, Instant},
};

pub fn runtime() -> Result<&'static Runtime> {
    static RT: OnceLock<Result<Runtime>> = OnceLock::new();
    RT.get_or_init(|| {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(4)
            .enable_all()
            .thread_name("pet-llm")
            .build()
            .map_err(|_| "LLM runtime unavailable".into())
    })
    .as_ref()
    .map_err(Clone::clone)
}

fn client(url: &Url) -> Result<&'static Client> {
    static LOCAL: OnceLock<Result<Client>> = OnceLock::new();
    static REMOTE: OnceLock<Result<Client>> = OnceLock::new();
    let local = match url.host_str() {
        Some("localhost" | "[::1]") => true,
        Some(host) => host
            .parse::<std::net::Ipv4Addr>()
            .is_ok_and(|ip| ip.is_loopback()),
        None => false,
    };
    let pool = if local { &LOCAL } else { &REMOTE };
    pool.get_or_init(|| {
        let mut b = Client::builder()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(Duration::from_secs(20))
            .pool_idle_timeout(Duration::from_secs(60))
            .pool_max_idle_per_host(8)
            .user_agent("BANDORI-PET-REV");
        if local {
            b = b.no_proxy()
        }
        b.build()
            .map_err(|_| "TLS client initialization failed".into())
    })
    .as_ref()
    .map_err(Clone::clone)
}

pub struct Request {
    pub url: Url,
    pub headers: HashMap<String, String>,
    pub body: Option<Value>,
    pub stream: bool,
    pub tags: bool,
    pub first: Duration,
    pub idle: Duration,
    pub total: Duration,
}

impl Request {
    pub fn new(url: &str, body: Option<Value>) -> Result<Self> {
        let url = Url::parse(url).map_err(|_| "Invalid API URL")?;
        if !matches!(url.scheme(), "http" | "https")
            || !url.username().is_empty()
            || url.password().is_some()
        {
            return Err("Invalid API URL".into());
        }
        let stream = body.as_ref().is_some_and(|b| b["stream"] == true);
        Ok(Self {
            url,
            body,
            stream,
            headers: HashMap::new(),
            tags: false,
            first: Duration::from_secs(180),
            idle: Duration::from_secs(180),
            total: Duration::from_secs(900),
        })
    }
    pub fn start(self) -> Result<Stream> {
        self.start_inner(None)
    }

    pub(crate) fn start_inner(self, shared: Option<Arc<Value>>) -> Result<Stream> {
        static IDS: AtomicU64 = AtomicU64::new(1);
        static LIMITER: Semaphore = Semaphore::const_new(32);
        static ADMISSION: Semaphore = Semaphore::const_new(128);
        let admission = ADMISSION.try_acquire().map_err(|_| "LLM queue full")?;
        let (tx, rx) = mpsc::channel(65);
        // Keep one slot available even when a stalled consumer exhausts its deadline.
        let terminal = tx
            .clone()
            .try_reserve_owned()
            .map_err(|_| "LLM queue closed")?;
        let task = runtime()?.spawn(async move {
            let _admission = admission;
            let work = async {
                let _permit = LIMITER.acquire().await.map_err(|_| "LLM unavailable")?;
                let body = shared.as_deref().or(self.body.as_ref());
                self.execute(&tx, body).await
            };
            let result = match timeout(self.total, work).await {
                Ok(Ok(e)) => e,
                Ok(Err(e)) => Event::Error(e),
                Err(_) => Event::Error("Total timeout".into()),
            };
            // The receiver may immediately mutate its request for a tool round.
            // Release our share before waking it on another runtime thread.
            drop(shared);
            terminal.send(result);
        });
        Ok(Stream {
            id: IDS.fetch_add(1, Ordering::Relaxed),
            rx,
            ended: false,
            cancel: Cancel {
                handle: task.abort_handle(),
                flag: Arc::default(),
            },
        })
    }

    async fn execute(&self, tx: &mpsc::Sender<Event>, body: Option<&Value>) -> Result<Event> {
        let client = client(&self.url)?;
        let first = Instant::now() + self.first;
        let mut attempt = 0;
        let mut response = loop {
            let mut req = match body {
                Some(_) => client.post(self.url.clone()),
                None => client.get(self.url.clone()),
            };
            for (key, value) in &self.headers {
                if [
                    "host",
                    "proxy-authorization",
                    "content-length",
                    "transfer-encoding",
                ]
                .iter()
                .any(|s| key.eq_ignore_ascii_case(s))
                {
                    return Err("Invalid request header".into());
                }
                req = req.header(key, value);
            }
            // Apply custom Content-Type before json() adds its default.
            if let Some(body) = body {
                req = req.json(body);
            }
            let r = timeout_at(first, req.send())
                .await
                .map_err(|_| "First event timeout")?
                .map_err(|e| {
                    if e.is_timeout() {
                        "Connection timeout"
                    } else {
                        "Network request failed"
                    }
                })?;
            let status = r.status().as_u16();
            if r.status().is_success() {
                break r;
            }
            // Only idempotent model discovery can be replayed.
            if body.is_none() {
                if let Some(delay) = backoff(
                    status,
                    attempt,
                    r.headers().get(RETRY_AFTER).and_then(|h| h.to_str().ok()),
                ) {
                    drop(r);
                    timeout_at(first, tokio::time::sleep(delay))
                        .await
                        .map_err(|_| "First event timeout")?;
                    attempt += 1;
                    continue;
                }
            }
            let hint = timeout(Duration::from_secs(2), error_hint(r))
                .await
                .unwrap_or("");
            return Ok(Event::Http(status, hint));
        };
        let mut decoder = Decoder::new(self.tags);
        let mut plain_json = response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| {
                v.split(';')
                    .next()
                    .is_some_and(|mime| mime.trim().eq_ignore_ascii_case("application/json"))
            });
        let mut detected = false;
        let mut bytes = vec![];
        let mut deadline = first;
        while let Some(chunk) = timeout_at(deadline, response.chunk())
            .await
            .map_err(|_| {
                if decoder.frames == 0 && bytes.is_empty() {
                    "First event timeout"
                } else {
                    "Read timeout"
                }
            })?
            .map_err(|_| "Response interrupted")?
        {
            if self.stream && plain_json && !detected {
                if let Some(first) = chunk.iter().find(|b| !b.is_ascii_whitespace()) {
                    detected = true;
                    plain_json = *first == b'{';
                }
            }
            if !self.stream || plain_json {
                if bytes.len() + chunk.len() > LIMIT {
                    return Err("Response too large".into());
                }
                bytes.extend_from_slice(&chunk);
                deadline = Instant::now() + self.idle;
                continue;
            }
            let before = decoder.frames;
            for part in chunk.chunks(16384) {
                let batch = decoder.feed(part)?;
                if !batch.is_empty() {
                    tx.send(Event::Deltas(batch))
                        .await
                        .map_err(|_| "Cancelled")?;
                }
                if decoder.done() {
                    break;
                }
            }
            if decoder.done() {
                break;
            }
            if decoder.frames != before {
                deadline = Instant::now() + self.idle;
            }
            if Instant::now() >= deadline {
                return Err("Stream timeout".into());
            }
        }
        if !self.stream || plain_json {
            let mut value: Value =
                serde_json::from_slice(&bytes).map_err(|_| "Invalid JSON response")?;
            if !value["error"].is_null() {
                return Err("Model returned an error".into());
            }
            if !self.stream {
                return Ok(Event::Json(value));
            }
            if value["type"].is_null()
                && (value["object"] == "response" || value["output"].is_array())
            {
                value["type"] = Value::from("response");
            }
            let mut batch = vec![];
            decoder.output.frame(&value, &mut batch)?;
            decoder.frames += 1;
            if !batch.is_empty() {
                tx.send(Event::Deltas(batch))
                    .await
                    .map_err(|_| "Cancelled")?;
            }
        }
        let last = decoder.finish()?;
        if !last.is_empty() {
            tx.send(Event::Deltas(last))
                .await
                .map_err(|_| "Cancelled")?;
        }
        Ok(Event::Finished(Box::new(decoder.output)))
    }
}

async fn error_hint(mut response: Response) -> &'static str {
    // Providers can echo Authorization, prompts or query keys. Only export fixed classifications.
    let mut data = vec![];
    while let Ok(Some(chunk)) = response.chunk().await {
        data.extend_from_slice(&chunk[..chunk.len().min(8192 - data.len())]);
        if data.len() == 8192 {
            break;
        }
    }
    let text = String::from_utf8_lossy(&data).to_ascii_lowercase();
    if ["tool", "function call", "function_call"]
        .iter()
        .any(|s| text.contains(s))
        && [
            "unsupported",
            "not support",
            "unknown parameter",
            "unrecognized",
            "invalid parameter",
        ]
        .iter()
        .any(|s| text.contains(s))
    {
        "Unsupported tools"
    } else if [
        "quota",
        "billing",
        "balance",
        "credit",
        "payment required",
        "余额",
        "额度",
        "欠费",
        "账单",
    ]
    .iter()
    .any(|s| text.contains(s))
    {
        "quota"
    } else if [
        "api key",
        "api_key",
        "unauthorized",
        "authentication",
        "invalid token",
        "forbidden",
        "鉴权",
        "密钥",
        "未授权",
    ]
    .iter()
    .any(|s| text.contains(s))
    {
        "api_key"
    } else if [
        "model_not_found",
        "model not found",
        "model does not exist",
        "unknown model",
        "模型不存在",
    ]
    .iter()
    .any(|s| text.contains(s))
    {
        "model_not_found"
    } else {
        ""
    }
}

fn backoff(status: u16, attempt: u32, header: Option<&str>) -> Option<Duration> {
    if attempt >= 2 || !matches!(status, 429 | 500 | 502 | 503 | 504) {
        return None;
    }
    let delay = header
        .and_then(|s| {
            s.parse().ok().map(Duration::from_secs).or_else(|| {
                httpdate::parse_http_date(s)
                    .ok()
                    .map(|date| date.duration_since(SystemTime::now()).unwrap_or_default())
            })
        })
        .unwrap_or(Duration::from_millis(250 << attempt));
    (delay <= Duration::from_secs(30)).then_some(delay)
}

#[derive(Debug)]
pub enum Event {
    Deltas(Vec<Delta>),
    Finished(Box<Output>),
    Json(Value),
    Http(u16, &'static str),
    Error(String),
    Cancelled,
}
#[derive(Clone)]
pub struct Cancel {
    handle: AbortHandle,
    flag: Arc<AtomicBool>,
}
impl Cancel {
    pub fn cancel(&self) {
        self.flag.store(true, Ordering::Release);
        self.handle.abort();
    }
    pub fn cancelled(&self) -> bool {
        self.flag.load(Ordering::Acquire)
    }
}
pub struct Stream {
    pub id: u64,
    pub cancel: Cancel,
    rx: mpsc::Receiver<Event>,
    ended: bool,
}
impl Drop for Stream {
    fn drop(&mut self) {
        self.cancel.cancel()
    }
}
impl Stream {
    pub async fn recv(&mut self) -> Option<Event> {
        if self.ended {
            return None;
        }
        let event = self.rx.recv().await;
        if self.cancel.cancelled() {
            self.ended = true;
            self.rx.close();
            while self.rx.try_recv().is_ok() {}
            return Some(Event::Cancelled);
        }
        self.ended = !matches!(event, Some(Event::Deltas(_)));
        Some(event.unwrap_or_else(|| Event::Error("LLM task stopped".into())))
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn retry_policy() {
        assert_eq!(backoff(429, 0, Some("3")), Some(Duration::from_secs(3)));
        assert_eq!(backoff(503, 1, None), Some(Duration::from_millis(500)));
        assert_eq!(backoff(429, 2, None), None);
        assert_eq!(backoff(401, 0, None), None);
        assert_eq!(backoff(502, 0, Some("90")), None);
    }
}
