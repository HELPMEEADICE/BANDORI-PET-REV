use crate::{
    protocol::{self, Id},
    stdio::Pipe,
    CancellationToken, Error, Result,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    sync::atomic::{AtomicI64, Ordering},
    time::Duration,
};
use tokio::sync::{OnceCell, Semaphore};

/// Structural identity. Never derive Debug or render this key in diagnostics.
#[derive(Default, Deserialize, Eq, PartialEq, Hash, Clone)]
#[serde(default)]
pub struct Config {
    pub label: String,
    pub transport: String,
    pub url: String,
    pub headers: BTreeMap<String, String>,
    pub authorization: String,
    pub command: String,
    pub args: Vec<String>,
    pub cwd: String,
    pub env: BTreeMap<String, String>,
    pub timeout_seconds: Option<u64>,
    pub max_concurrency: Option<usize>,
}

impl Config {
    pub fn timeout(&self) -> Duration {
        Duration::from_secs(self.timeout_seconds.unwrap_or(30).clamp(1, 3600))
    }
}

enum Transport {
    Stdio(Pipe),
    Http(crate::http::Http),
}

enum Channel<'a> {
    Stdio(&'a Pipe),
    Http(crate::http::Channel<'a>),
}

impl Transport {
    async fn close(&self) {
        match self {
            Self::Stdio(pipe) => pipe.close().await,
            Self::Http(http) => http.close(),
        }
    }

    async fn channel(&self, client: &Client) -> Result<Channel<'_>> {
        match self {
            Self::Stdio(pipe) => Ok(Channel::Stdio(pipe)),
            Self::Http(http) => Ok(Channel::Http(http.channel(client).await?)),
        }
    }

    fn alive(&self) -> bool {
        match self {
            Self::Stdio(p) => p.alive(),
            Self::Http(_) => true,
        }
    }
}

pub struct Client {
    config: Config,
    seq: AtomicI64,
    transport: OnceCell<Transport>,
    closed: CancellationToken,
    slots: Semaphore,
    admission: Semaphore,
}

impl Client {
    pub fn new(config: Config) -> Self {
        let concurrency = config
            .max_concurrency
            .unwrap_or(if config.transport == "http" { 16 } else { 1 })
            .clamp(1, 128);
        Self {
            config,
            seq: AtomicI64::new(1),
            transport: OnceCell::new(),
            closed: CancellationToken::new(),
            slots: Semaphore::new(concurrency),
            admission: Semaphore::new(256),
        }
    }

    pub fn alive(&self) -> bool {
        !self.closed.is_cancelled() && self.transport.get().is_none_or(Transport::alive)
    }

    pub(crate) fn id(&self) -> Id {
        Id::Number(self.seq.fetch_add(1, Ordering::Relaxed))
    }

    pub async fn close(&self) {
        self.closed.cancel();
        if let Some(transport) = self.transport.get() {
            transport.close().await;
        }
    }

    async fn send(&self, channel: &Channel<'_>, method: &str, params: Value) -> Result<Value> {
        match channel {
            Channel::Stdio(p) => {
                let id = self.id();
                p.send(Some(id.clone()), protocol::request(id, method, params))
                    .await
            }
            Channel::Http(h) => h.send(self, method, params).await,
        }
    }

    async fn connect(&self) -> Result<Transport> {
        if self.config.transport == "http" {
            return Ok(Transport::Http(crate::http::Http::new(&self.config)?));
        }
        if !matches!(self.config.transport.as_str(), "" | "stdio") {
            return Err(Error::Protocol("Invalid MCP transport"));
        }
        let pipe = Pipe::open(&self.config).await?;
        let handshake = async {
            let id = self.id();
            let init = pipe
                .send(
                    Some(id.clone()),
                    protocol::request(id, "initialize", protocol::initialize("BandoriPet")),
                )
                .await?;
            negotiate(&init)?;
            // Keep Chat's existing sequence (initialize=1, initialized consumes 2).
            self.id();
            pipe.send(
                None,
                protocol::notification("notifications/initialized", json!({})),
            )
            .await?;
            Ok(())
        }
        .await;
        if let Err(e) = handshake {
            pipe.close().await;
            return Err(e);
        }
        Ok(Transport::Stdio(pipe))
    }

    /// The deadline includes admission, handshake and all pages. Dropping this
    /// future also unregisters any in-flight request (e.g. Chat turn abort).
    pub async fn request(
        &self,
        method: &'static str,
        params: Value,
        cancel: &CancellationToken,
    ) -> Result<Value> {
        static GLOBAL: Semaphore = Semaphore::const_new(512);
        let _global = GLOBAL.try_acquire().map_err(|_| Error::Busy)?;
        let _admitted = self.admission.try_acquire().map_err(|_| Error::Busy)?;
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(Error::Cancelled),
            _ = self.closed.cancelled() => Err(Error::Closed),
            _ = tokio::time::sleep(self.config.timeout()) => Err(Error::Timeout(method)),
            result = self.execute(method, params) => result,
        }
    }

    async fn execute(&self, method: &str, params: Value) -> Result<Value> {
        let _active = self.slots.acquire().await.map_err(|_| Error::Closed)?;
        let transport = self.transport.get_or_try_init(|| self.connect()).await?;
        // close() may have raced publication of the new transport.
        if self.closed.is_cancelled() {
            transport.close().await;
            return Err(Error::Closed);
        }
        let channel = transport.channel(self).await?;
        match method {
            "initialize" => Ok(Value::Null),
            "tools/list"
                if matches!(&channel, Channel::Http(h) if h.stateful())
                    && params.get("cursor").is_none() =>
            {
                // Restart the whole discovery once. Partial results and cursors
                // belong to the expired session and cannot be carried forward.
                match self.list(&channel, params.clone()).await {
                    Err(Error::Http(404)) => {
                        let fresh = transport.channel(self).await?;
                        self.list(&fresh, params).await
                    }
                    result => result,
                }
            }
            "tools/list" => self.list(&channel, params).await,
            _ => self.send(&channel, method, params).await,
        }
    }

    async fn list(&self, channel: &Channel<'_>, mut params: Value) -> Result<Value> {
        let mut tools = Vec::new();
        let mut budget = crate::codec::MAX_MESSAGE;
        for _ in 0..128 {
            let mut page = self.send(channel, "tools/list", params).await?;
            let Some(Value::Array(mut items)) = page.get_mut("tools").map(Value::take) else {
                return Err(Error::Protocol("Invalid MCP tools/list result"));
            };
            if tools.len() + items.len() > 16384 {
                return Err(Error::Protocol("Too many MCP tools"));
            }
            if !tools.is_empty() || page.get("nextCursor").is_some() {
                let bytes =
                    serde_json::to_vec(&items).map_err(|_| Error::Protocol("Invalid MCP tools"))?;
                budget = budget
                    .checked_sub(bytes.len())
                    .ok_or(Error::Protocol("MCP tool list too large"))?;
            }
            let Some(cursor) = page.get("nextCursor").filter(|v| !v.is_null()) else {
                if tools.is_empty() {
                    page["tools"] = Value::Array(items);
                } else {
                    tools.append(&mut items);
                    page["tools"] = Value::Array(tools);
                }
                return Ok(page);
            };
            if !cursor.is_string() {
                return Err(Error::Protocol("Invalid MCP cursor"));
            }
            tools.append(&mut items);
            params = json!({"cursor":cursor});
        }
        Err(Error::Protocol("Too many MCP tool pages"))
    }
}

pub(crate) fn negotiate(init: &Value) -> Result<()> {
    if !init.is_object() || init.get("capabilities").is_some_and(|v| !v.is_object()) {
        return Err(Error::Protocol("Invalid MCP initialization"));
    }
    // Some older servers omit optional discovery metadata altogether.
    if let Some(version) = init.get("protocolVersion") {
        if !matches!(
            version.as_str(),
            Some(protocol::VERSION | "2025-03-26" | "2024-11-05")
        ) {
            return Err(Error::Protocol("Unsupported MCP protocol version"));
        }
    }
    Ok(())
}
