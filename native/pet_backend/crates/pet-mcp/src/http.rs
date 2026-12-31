//! Streamable HTTP POST. Each endpoint owns its credentials and connection pool.
use crate::{
    client::negotiate,
    codec::{parse_json, MAX_MESSAGE},
    protocol::{self, Id},
    sse, Client, Config, Error, Result,
};
use reqwest::{
    header::{HeaderMap, HeaderName, HeaderValue, AUTHORIZATION},
    Response, Url,
};
use serde_json::{json, Value};
use std::{
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::sync::{OnceCell, Semaphore};

#[derive(Clone)]
struct Endpoint {
    url: Url,
    client: reqwest::Client,
}

pub(crate) struct Http {
    current: Mutex<Option<Arc<Generation>>>,
}

struct Generation {
    endpoint: Endpoint,
    session: OnceCell<Session>,
}

// Bind all pages of one discovery to the same session. An unrelated 404
// cannot move an in-flight cursor to a newer generation.
pub(crate) struct Channel<'a> {
    owner: &'a Http,
    generation: Arc<Generation>,
}

#[derive(Clone)]
struct Session {
    id: Option<HeaderValue>,
    version: String,
}

/// Apply identical URL restrictions to local HTTP and provider-delegated
/// connectors. Do not include the input or parse error in diagnostics.
pub fn endpoint(raw: &str) -> Result<Url> {
    let invalid = Error::Protocol("Invalid MCP HTTP URL");
    let url = Url::parse(raw.trim()).map_err(|_| invalid.clone())?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.has_host()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
        || raw.chars().any(char::is_control)
    {
        return Err(invalid);
    }
    Ok(url)
}

impl Http {
    pub fn new(config: &Config) -> Result<Self> {
        let url = endpoint(&config.url)?;
        let mut headers = HeaderMap::new();
        let bad = Error::Protocol("Invalid MCP HTTP header");
        if config.headers.len() > 128 {
            return Err(bad);
        }
        for (name, value) in &config.headers {
            let name = HeaderName::from_bytes(name.as_bytes()).map_err(|_| bad.clone())?;
            if matches!(
                name.as_str(),
                "host"
                    | "proxy-authorization"
                    | "transfer-encoding"
                    | "content-length"
                    | "connection"
                    | "upgrade"
                    | "te"
                    | "trailer"
                    | "content-type"
                    | "accept"
                    | "mcp-session-id"
                    | "mcp-protocol-version"
            ) || headers.contains_key(&name)
            {
                return Err(bad);
            }
            let mut value = HeaderValue::from_str(value).map_err(|_| bad.clone())?;
            value.set_sensitive(true);
            headers.insert(name, value);
        }
        let token = config.authorization.trim();
        if !token.is_empty() {
            let mut auth = if token
                .get(..7)
                .is_some_and(|s| s.eq_ignore_ascii_case("bearer "))
            {
                HeaderValue::from_str(token)
            } else {
                HeaderValue::from_str(&format!("Bearer {token}"))
            }
            .map_err(|_| bad)?;
            auth.set_sensitive(true);
            headers.insert(AUTHORIZATION, auth);
        }
        let mut builder = reqwest::Client::builder()
            .default_headers(headers)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(config.timeout().min(Duration::from_secs(20)))
            .pool_idle_timeout(Duration::from_secs(60))
            .pool_max_idle_per_host(8);
        if url.host_str().is_some_and(|h| {
            matches!(h, "localhost" | "[::1]")
                || h.parse::<std::net::Ipv4Addr>()
                    .is_ok_and(|ip| ip.is_loopback())
        }) {
            builder = builder.no_proxy();
        }
        if url.scheme() == "http" {
            builder = builder.tls_built_in_root_certs(false);
        }
        let client = builder.build().map_err(|_| Error::Network)?;
        Ok(Self {
            current: Mutex::new(Some(Arc::new(Generation {
                endpoint: Endpoint { client, url },
                session: OnceCell::new(),
            }))),
        })
    }

    pub fn close(&self) {
        // Release idle sockets even if the host retains the closed handle.
        let previous = self
            .current
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take();
        drop(previous);
    }

    pub async fn channel(&self, client: &Client) -> Result<Channel<'_>> {
        let generation = self
            .current
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
            .ok_or(Error::Closed)?;
        generation
            .session
            .get_or_try_init(|| generation.endpoint.initialize(client))
            .await?;
        Ok(Channel {
            owner: self,
            generation,
        })
    }
}

impl Channel<'_> {
    pub fn stateful(&self) -> bool {
        self.generation
            .session
            .get()
            .is_some_and(|s| s.id.is_some())
    }

    pub async fn send(&self, client: &Client, method: &str, params: Value) -> Result<Value> {
        let endpoint = &self.generation.endpoint;
        let session = self.generation.session.get().ok_or(Error::Closed)?;
        let id = client.id();
        let request = protocol::request(id.clone(), method, params);
        let mut cancel = OnCancel(Some((endpoint, session, &id)));
        let response = endpoint.post(Some(session), &request).await;
        drop(request);
        let result = match response {
            Ok(r) => receive(r, &id).await,
            Err(e) => Err(e),
        };
        cancel.0 = None;
        if matches!(result, Err(Error::Http(404))) && session.id.is_some() {
            let mut current = self.owner.current.lock().unwrap_or_else(|e| e.into_inner());
            if current
                .as_ref()
                .is_some_and(|g| Arc::ptr_eq(&self.generation, g))
            {
                *current = Some(Arc::new(Generation {
                    endpoint: endpoint.clone(),
                    session: OnceCell::new(),
                }));
            }
        }
        result
    }
}

impl Endpoint {
    async fn initialize(&self, client: &Client) -> Result<Session> {
        let id = client.id();
        let request =
            protocol::request(id.clone(), "initialize", protocol::initialize("BandoriPet"));
        let response = self.post(None, &request).await?;
        let mut session_id = response.headers().get("mcp-session-id").cloned();
        if let Some(header) = &mut session_id {
            if header.is_empty()
                || header.len() > 8192
                || !header.as_bytes().iter().all(u8::is_ascii_graphic)
            {
                return Err(Error::Protocol("Invalid MCP session ID"));
            }
            header.set_sensitive(true);
        }
        let init = receive(response, &id).await?;
        negotiate(&init)?;
        let session = Session {
            id: session_id,
            version: init["protocolVersion"]
                .as_str()
                .unwrap_or(protocol::VERSION)
                .to_owned(),
        };
        client.id();
        let notification = protocol::notification("notifications/initialized", json!({}));
        self.post(Some(&session), &notification).await?;
        Ok(session)
    }

    async fn post(&self, session: Option<&Session>, payload: &Value) -> Result<Response> {
        let bytes =
            serde_json::to_vec(payload).map_err(|_| Error::Protocol("Invalid MCP request"))?;
        if bytes.len() > MAX_MESSAGE {
            return Err(Error::Protocol("MCP request too large"));
        }
        let mut request = self
            .client
            .post(self.url.clone())
            .header("Accept", "application/json, text/event-stream")
            .header("Content-Type", "application/json")
            .body(bytes);
        if let Some(session) = session {
            request = request.header("MCP-Protocol-Version", &session.version);
            if let Some(id) = &session.id {
                request = request.header("Mcp-Session-Id", id);
            }
        }
        let response = request.send().await.map_err(|_| Error::Network)?;
        if !response.status().is_success() {
            return Err(Error::Http(response.status().as_u16()));
        }
        Ok(response)
    }
}

// Only an abandoned request triggers a notification. Bound both lifetime
// and admission, without keeping the caller waiting on a second round trip.
struct OnCancel<'a>(Option<(&'a Endpoint, &'a Session, &'a Id)>);
impl Drop for OnCancel<'_> {
    fn drop(&mut self) {
        static LIMIT: Semaphore = Semaphore::const_new(32);
        let Some((endpoint, session, id)) = self.0.take() else {
            return;
        };
        let (Ok(permit), Ok(rt)) = (LIMIT.try_acquire(), tokio::runtime::Handle::try_current())
        else {
            return;
        };
        let (endpoint, session) = (endpoint.clone(), session.clone());
        let message =
            protocol::cancelled(id.clone(), "User requested cancellation or request timeout");
        rt.spawn(async move {
            let _permit = permit;
            let _ = tokio::time::timeout(
                Duration::from_secs(2),
                endpoint.post(Some(&session), &message),
            )
            .await;
        });
    }
}

async fn receive(mut response: Response, id: &Id) -> Result<Value> {
    if response
        .content_length()
        .is_some_and(|n| n > MAX_MESSAGE as u64)
    {
        return Err(Error::Protocol("MCP HTTP response too large"));
    }
    let mut decoder = Body::default();
    while let Some(chunk) = response.chunk().await.map_err(|_| Error::Network)? {
        if let Some(message) = decoder.feed(&chunk, Some(id))? {
            return protocol::result(message);
        }
    }
    protocol::result(decoder.finish(Some(id))?)
}

/// Some existing endpoints send raw JSON with the SSE media type, or omit it.
/// Sniff the first non-whitespace byte once, then decode only that format.
#[derive(Default)]
pub struct Body {
    total: usize,
    events: Option<sse::Decoder>,
    json: Vec<u8>,
}
impl Body {
    pub fn feed(&mut self, bytes: &[u8], id: Option<&Id>) -> Result<Option<Value>> {
        self.total = self.total.saturating_add(bytes.len());
        if self.total > MAX_MESSAGE {
            return Err(Error::Protocol("MCP HTTP response too large"));
        }
        let mut bytes = bytes;
        if self.events.is_none() && self.json.is_empty() {
            bytes = bytes.trim_ascii_start();
            if bytes.is_empty() {
                return Ok(None);
            }
            if !matches!(bytes[0], b'{' | b'[') {
                self.events = Some(sse::Decoder::default());
            }
        }
        if let Some(events) = &mut self.events {
            events.feed(bytes)?;
            while let Some(message) = events.next_message()? {
                if id.is_none() || protocol::response_id(&message).as_ref() == id {
                    return Ok(Some(message));
                }
            }
        } else {
            self.json.extend_from_slice(bytes);
        }
        Ok(None)
    }
    pub fn finish(&mut self, id: Option<&Id>) -> Result<Value> {
        let missing = Error::Protocol("HTTP MCP server returned no matching response event");
        let value = if let Some(events) = &mut self.events {
            events.finish()?.ok_or_else(|| missing.clone())?
        } else {
            parse_json(&self.json)?
        };
        if id.is_some() && protocol::response_id(&value).as_ref() != id {
            return Err(missing);
        }
        Ok(value)
    }
}
