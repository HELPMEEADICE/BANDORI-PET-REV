//! Loopback-only AI and external-chat ingress. Each listener owns all its
//! connections. Reconfiguration revokes outstanding readers and their tokens.
use crate::{
    context::{number, text, Context},
    external, onebot,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use http_body_util::{BodyExt, Full, Limited};
use hyper::{
    body::{Bytes, Incoming},
    header::{HeaderValue, AUTHORIZATION, CONTENT_LENGTH, CONTENT_TYPE},
    server::conn::http1,
    service::service_fn,
    HeaderMap, Method, Request, Response, StatusCode,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde_json::{json, Value};
use std::{convert::Infallible, io, net::Ipv4Addr, sync::Arc, time::Duration};
use subtle::ConstantTimeEq;
use tokio::{
    net::TcpListener,
    task::JoinSet,
    time::{sleep, timeout},
};
use url::form_urlencoded;

const BODY_LIMIT: usize = 1024 * 1024;
const RESPONSE_LIMIT: usize = 32 * 1024 * 1024;
const IO_TIMEOUT: Duration = Duration::from_secs(5);
const CONNECTION_LIMIT: usize = 32;
type Reply = Response<Full<Bytes>>;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Endpoint {
    Ai,
    Chat,
}

struct Binding {
    kind: Endpoint,
    port: u16,
    token: String,
    permit: crate::Permit,
}

impl Endpoint {
    fn token_key(self) -> &'static str {
        match self {
            Self::Ai => "ai_status_token",
            Self::Chat => "chat_integration_token",
        }
    }

    fn endpoint(self, cfg: &Value) -> Option<(u16, &str)> {
        let (enabled, key, default) = match self {
            Self::Ai => ("ai_status_port_enabled", "ai_status_port", 38472),
            Self::Chat => ("chat_integration_enabled", "chat_integration_port", 38473),
        };
        if cfg[enabled] != true {
            return None;
        }
        Some((
            number(&cfg[key], default).clamp(1024, 65535) as u16,
            text(&cfg[self.token_key()]),
        ))
    }

    pub(crate) fn authority(self, routes: &crate::authority::Routes) -> &crate::Authority {
        match self {
            Self::Ai => &routes.http_ai,
            Self::Chat => &routes.http_chat,
        }
    }

    pub(crate) fn changed(self, before: &Value, after: &Value) -> bool {
        self.endpoint(before) != self.endpoint(after)
    }

    fn binding(self, ctx: &Context) -> Option<Binding> {
        let cfg = ctx.settings.borrow();
        let (port, token) = self.endpoint(&cfg)?;
        Some(Binding {
            kind: self,
            port,
            token: token.to_owned(),
            permit: self.authority(&ctx.routes).issue(),
        })
    }

    fn info(self) -> Reply {
        success(match self {
            Self::Ai => json!({"ok":true,"service":"BandoriPet AI status port"}),
            Self::Chat => json!({
                "ok":true,"service":"BandoriPet chat integration port",
                "endpoints":["/chat-events","/chat-read"],
                "formats":["application/json","application/x-www-form-urlencoded","text/plain","query"],
            }),
        })
    }
}

pub(crate) async fn supervise(mut ctx: Context, endpoint: Endpoint) {
    loop {
        ctx.settings.borrow_and_update();
        if let Some(bind) = endpoint.binding(&ctx) {
            if bind.token.is_empty() {
                let cfg = ctx.cfg();
                if !bind.permit.valid() {
                    continue;
                }
                // Never expose a temporary unauthenticated listener, even when
                // opening the configuration transaction fails.
                let mut bytes = [0u8; 18];
                if getrandom::fill(&mut bytes).is_ok()
                    && ctx
                        .patch(
                            &cfg,
                            json!({(endpoint.token_key()): URL_SAFE_NO_PAD.encode(bytes)}),
                            &bind.permit,
                        )
                        .await
                {
                    if ctx.settings.changed().await.is_err() {
                        break;
                    }
                    continue;
                }
                tracing::warn!(?endpoint, "local service token could not be saved");
            } else {
                let port = bind.port;
                match serve(ctx.clone(), Arc::new(bind)).await {
                    Ok(()) => continue,
                    Err(err) => {
                        tracing::warn!(?endpoint, port, error=%err, "local listener unavailable")
                    }
                }
            }
            tokio::select! {
                _ = sleep(Duration::from_secs(30)) => (),
                updated = ctx.settings.changed() => if updated.is_err() { break; }
            }
        } else if ctx.settings.changed().await.is_err() {
            break;
        }
    }
}

async fn serve(mut ctx: Context, mut bind: Arc<Binding>) -> io::Result<()> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, bind.port)).await?;
    let mut tasks = JoinSet::new();
    loop {
        tokio::select! {
            biased;
            changed = ctx.settings.changed() => {
                let next=bind.kind.binding(&ctx);
                let Some(next)=next.filter(|new|changed.is_ok()&&new.port==bind.port&&!new.token.is_empty())else{
                    drop(listener);
                    tasks.shutdown().await;
                    return Ok(());
                };
                if !bind.permit.valid() || next.token != bind.token {
                    // Keep the listener and its OS accept queue. Dropping it
                    // after aborting the old readers could reset a new caller
                    // that connected as soon as its previous reader closed.
                    tasks.shutdown().await;
                    bind=Arc::new(next);
                }
            }
            Some(result) = tasks.join_next(), if !tasks.is_empty() => {
                if result.is_err() { tracing::error!("loopback request handler failed"); }
            }
            connection = listener.accept(), if tasks.len() < CONNECTION_LIMIT => {
                let (socket, _) = connection?;
                if let Err(err) = socket.set_nodelay(true) {
                    tracing::debug!(error=%err, "could not disable Nagle on loopback connection");
                }
                let service = ctx.clone();
                let binding = bind.clone();
                tasks.spawn(async move {
                    let handler = service_fn(move |request| {
                        let ctx = service.clone();
                        let binding = binding.clone();
                        async move { Ok::<_,Infallible>(dispatch(ctx, &binding, request).await) }
                    });
                    // One request per connection, as in the historical server.
                    // The outer deadline also bounds a client not reading its response.
                    let mut builder = http1::Builder::new();
                    builder.timer(TokioTimer::new()).header_read_timeout(IO_TIMEOUT)
                        .keep_alive(false).max_buf_size(64 * 1024);
                    let conn = builder.serve_connection(TokioIo::new(socket),handler);
                    let _ = timeout(Duration::from_secs(60), conn).await;
                });
            }
        }
    }
}

fn response(status: StatusCode, payload: Value) -> Reply {
    let body = if status == StatusCode::NO_CONTENT {
        Bytes::new()
    } else {
        Bytes::from(payload.to_string())
    };
    let mut result = Response::new(Full::new(body));
    *result.status_mut() = status;
    let headers = result.headers_mut();
    headers.insert(
        "access-control-allow-origin",
        HeaderValue::from_static("http://127.0.0.1"),
    );
    headers.insert(
        "access-control-allow-headers",
        HeaderValue::from_static("Content-Type, Authorization, X-Bandori-Token"),
    );
    headers.insert(
        "access-control-allow-methods",
        HeaderValue::from_static("GET, POST, OPTIONS"),
    );
    headers.insert(
        CONTENT_TYPE,
        HeaderValue::from_static("application/json; charset=utf-8"),
    );
    result
}

fn success(data: Value) -> Reply {
    response(StatusCode::OK, data)
}
fn error(status: StatusCode, message: &str) -> Reply {
    response(status, json!({"ok":false,"error":message}))
}

fn authorized(headers: &HeaderMap, query: &str, token: &str) -> bool {
    if token.is_empty() {
        return false;
    }
    let matches = |bytes: &[u8]| bool::from(token.as_bytes().ct_eq(bytes));
    headers
        .get(AUTHORIZATION)
        .and_then(|v| v.as_bytes().strip_prefix(b"Bearer "))
        .is_some_and(matches)
        || headers
            .get("X-Bandori-Token")
            .is_some_and(|v| matches(v.as_bytes()))
        || form_urlencoded::parse(query.as_bytes())
            .find(|(k, _)| k == "token")
            .is_some_and(|(_, value)| matches(value.as_bytes()))
}

fn params(form: &str, query: bool) -> Value {
    let mut result = json!({});
    for (name, value) in form_urlencoded::parse(form.as_bytes()) {
        if !name.is_empty() && !(query && name == "token") {
            result[name.as_ref()] = Value::String(value.into_owned());
        }
    }
    result
}

async fn read_body(request: Request<Incoming>, kind: Endpoint) -> Result<Value, Reply> {
    if request
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|h| h.to_str().ok()?.parse::<u64>().ok())
        .is_some_and(|n| n > BODY_LIMIT as u64)
    {
        return Err(error(
            StatusCode::PAYLOAD_TOO_LARGE,
            "request body too large",
        ));
    }
    let content = request
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let raw = timeout(
        IO_TIMEOUT,
        Limited::new(request.into_body(), BODY_LIMIT).collect(),
    )
    .await
    .map_err(|_| error(StatusCode::REQUEST_TIMEOUT, "request body timeout"))?
    .map_err(|err| {
        if err.is::<http_body_util::LengthLimitError>() {
            error(StatusCode::PAYLOAD_TOO_LARGE, "request body too large")
        } else {
            error(StatusCode::BAD_REQUEST, "invalid request body")
        }
    })?
    .to_bytes();
    let bad = |msg| error(StatusCode::BAD_REQUEST, msg);
    if kind == Endpoint::Chat {
        if raw.is_empty() {
            return Ok(json!({}));
        }
        if content == "application/x-www-form-urlencoded" {
            return Ok(params(
                std::str::from_utf8(&raw).map_err(|_| bad("invalid form data"))?,
                false,
            ));
        }
        if content == "text/plain" {
            return Ok(
                json!({"text":std::str::from_utf8(&raw).map_err(|_| bad("invalid text data"))?}),
            );
        }
    }
    serde_json::from_slice(&raw).map_err(|_| bad("invalid json"))
}

fn db_error(err: pet_db::Error, index: Option<usize>) -> Reply {
    let (status, message) = match err {
        pet_db::Error::Invalid(reason) => (StatusCode::BAD_REQUEST, reason),
        _ => (
            StatusCode::INTERNAL_SERVER_ERROR,
            "database operation failed".to_owned(),
        ),
    };
    if let Some(n) = index {
        return response(
            status,
            json!({"ok":false,"error":message,"failed_index":n,"processed_count":n}),
        );
    }
    error(status, &message)
}

fn prepare_batch(
    data: Value,
    normalize: impl FnMut(Value) -> Option<Value>,
) -> std::result::Result<Vec<Option<Value>>, usize> {
    let events = match data {
        Value::Array(items) => items,
        item => vec![item],
    };
    // Validate and normalize the complete batch before the first database
    // write. Domain errors during processing still report the committed prefix.
    if let Some(index) = events.iter().position(|e| !e.is_object()) {
        return Err(index);
    }
    Ok(events.into_iter().map(normalize).collect())
}

async fn chat_events(ctx: &Context, data: Value, binding: &Binding) -> Reply {
    let prepared = match prepare_batch(data, onebot::normalize) {
        Ok(batch) => batch,
        Err(index) => {
            return error(
                StatusCode::BAD_REQUEST,
                &format!("event at index {index} must be an object"),
            )
        }
    };
    let mut results = Vec::new();
    let mut remaining = RESPONSE_LIMIT;
    for (i, event) in prepared.into_iter().enumerate() {
        let result = if let Some(event) = event {
            if ctx.stopped() || !binding.permit.valid() {
                return error(StatusCode::SERVICE_UNAVAILABLE, "listener closed");
            }
            match external::store(ctx, event, &binding.permit).await {
                Err(err) => return db_error(err, Some(i)),
                Ok(value) => value,
            }
        } else {
            json!({"ignored":true})
        };
        // Every insert returns recent unread messages. Prevent a small input
        // batch from expanding into an unbounded in-memory response.
        let Some(left) = remaining.checked_sub(result.to_string().len()) else {
            return response(
                StatusCode::PAYLOAD_TOO_LARGE,
                json!({
                    "ok":false,"error":"batch response too large","processed_count":i+1
                }),
            );
        };
        remaining = left;
        results.push(result);
    }
    if results.len() == 1 {
        success(json!({"ok":true,"count":1,"result":results.pop()}))
    } else {
        let mut response = json!({"ok":true,"count":results.len()});
        response["results"] = Value::Array(results);
        success(response)
    }
}

async fn dispatch(ctx: Context, binding: &Binding, request: Request<Incoming>) -> Reply {
    if ctx.stopped() || !binding.permit.valid() {
        return error(StatusCode::SERVICE_UNAVAILABLE, "listener closed");
    }
    let kind = binding.kind;
    let method = request.method();
    if *method == Method::OPTIONS {
        return response(StatusCode::NO_CONTENT, Value::Null);
    }
    let path = request.uri().path();
    let query = request.uri().query().unwrap_or("");
    let get = *method == Method::GET;
    if get && matches!(path, "/" | "/health") {
        return kind.info();
    }
    let read = path == "/chat-read";
    let not_found = || error(StatusCode::NOT_FOUND, "not found");
    if !get && method != Method::POST {
        return not_found();
    }
    match kind {
        Endpoint::Ai if get && path == "/ai-events" => return kind.info(),
        Endpoint::Ai if get || !matches!(path, "/ai-event" | "/ai-events") => return not_found(),
        Endpoint::Chat
            if !read
                && !matches!(
                    path,
                    "/chat-events" | "/chat-event" | "/chat-messages" | "/chat-message"
                ) =>
        {
            return not_found()
        }
        _ => (),
    }
    let fields = get.then(|| params(query, true));
    if fields.as_ref().is_some_and(|p| {
        !read
            && !["text", "content", "message", "body"]
                .iter()
                .any(|key| p.get(key).is_some())
    }) {
        return kind.info();
    }
    if !authorized(request.headers(), query, &binding.token) {
        return error(StatusCode::UNAUTHORIZED, "unauthorized");
    }
    let data = match fields {
        Some(value) => value,
        None => match read_body(request, kind).await {
            Ok(value) => value,
            Err(err) => return err,
        },
    };
    if ctx.stopped() || !binding.permit.valid() {
        return error(StatusCode::SERVICE_UNAVAILABLE, "listener closed");
    }
    if kind == Endpoint::Chat && !read {
        return chat_events(&ctx, data, binding).await;
    }
    if !data.is_object() {
        return error(StatusCode::BAD_REQUEST, "json body must be an object");
    }
    if read {
        match external::mark_read(&ctx, &data, &binding.permit).await {
            Ok(result) => success(json!({"ok":true,"result":result})),
            Err(err) => db_error(err, None),
        }
    } else if ctx.broadcast("AI_EVENT", &data, &binding.permit) {
        success(json!({"ok":true}))
    } else {
        error(StatusCode::INTERNAL_SERVER_ERROR, "event dispatch failed")
    }
}

#[cfg(test)]
mod batch_contract {
    use super::*;
    #[test]
    fn validate_before_normalizing_and_normalize_before_writing() {
        let data = json!([{"text":"first"},"invalid"]);
        assert_eq!(
            prepare_batch(data, |_| panic!("invalid batch normalized")),
            Err(1)
        );
        let mut seen = 0;
        let data = json!([{"text":"first"},{"post_type":"notice"}]);
        let batch = prepare_batch(data, |v| {
            seen += 1;
            onebot::normalize(v)
        })
        .unwrap();
        assert_eq!(seen, 2);
        assert_eq!(batch, [Some(json!({"text":"first"})), None]);
    }
}
