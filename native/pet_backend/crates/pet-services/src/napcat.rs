//! Forward OneBot WebSocket. All pending replies belong to exactly one
//! connection. A disconnect, token change or profile switch drops the entire
//! pipeline, including its in-flight model requests, before reconnecting.
use crate::{
    context::{number, text, Context},
    external,
    onebot::{mentions_self, normalize, scalar},
};
use futures_util::{stream::FuturesUnordered, SinkExt, StreamExt};
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::{
    sync::mpsc,
    time::{sleep, timeout},
};
use tokio_tungstenite::{
    connect_async_with_config,
    tungstenite::{
        client::IntoClientRequest, handshake::client::Request, protocol::WebSocketConfig, Message,
    },
};
use url::Url;
use uuid::Uuid;

const RECONNECT: Duration = Duration::from_secs(3);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(130);
const MAX_MESSAGE: usize = 1024 * 1024;

pub(crate) fn changed(a: &Value, b: &Value) -> bool {
    [
        "napcat_enabled",
        "napcat_ws_url",
        "napcat_access_token",
        "napcat_auto_reply_enabled",
        "napcat_reply_group_at_only",
        "napcat_reply_private",
        "napcat_reply_character",
        "napcat_reply_mention_sender",
        "napcat_save_policy",
        "napcat_group_retention_mode",
        "napcat_group_retention_days",
        "napcat_private_retention_mode",
        "napcat_private_retention_days",
        "llm_api_url",
        "llm_api_key",
        "llm_model_id",
        "llm_enable_thinking",
        "models",
        "character",
        "pov_mode",
        "pov_role_character",
        "pov_custom_prompt",
    ]
    .iter()
    .any(|&k| a[k] != b[k])
        || pet_agent::user_key(a) != pet_agent::user_key(b)
}

fn request(cfg: &Value) -> Option<Request> {
    let mut url = Url::parse(text(&cfg["napcat_ws_url"])).ok()?;
    if !matches!(url.scheme(), "ws" | "wss")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return None;
    }
    let token = text(&cfg["napcat_access_token"]);
    if !token.is_empty() {
        let query: Vec<_> = url
            .query_pairs()
            .filter(|(k, _)| k != "access_token")
            .map(|(k, v)| (k.into_owned(), v.into_owned()))
            .collect();
        url.query_pairs_mut()
            .clear()
            .extend_pairs(query)
            .append_pair("access_token", token);
    }
    let mut request = url.as_str().into_client_request().ok()?;
    if !token.is_empty() {
        request
            .headers_mut()
            .insert("Authorization", format!("Bearer {token}").parse().ok()?);
    }
    Some(request)
}

fn should_save(cfg: &Value, event: &Value) -> bool {
    match text(&cfg["napcat_save_policy"])
        .to_ascii_lowercase()
        .as_str()
    {
        "overlay_only" => false,
        "private_only" => event["chat_type"] != "group",
        _ => true,
    }
}

fn should_reply(cfg: &Value, raw: &Value) -> bool {
    if cfg["napcat_auto_reply_enabled"] != true || !raw.is_object() {
        return false;
    }
    if text(&raw["message_type"]).eq_ignore_ascii_case("group") {
        cfg["napcat_reply_group_at_only"] == false || mentions_self(raw)
    } else {
        cfg["napcat_reply_private"] != false
    }
}

fn from_wire(body: &str) -> Option<Value> {
    let data: Value = serde_json::from_str(body).ok()?;
    if !text(&data["post_type"]).eq_ignore_ascii_case("message") {
        return None;
    }
    let own = scalar(&data["self_id"]);
    if !own.is_empty() && scalar(&data["user_id"]) == own {
        return None;
    }
    normalize(data)
}

fn reply_action(raw: &Value, text_out: &str, mention: bool) -> Option<Value> {
    let user = &raw["user_id"];
    let group = &raw["group_id"];
    let uid = scalar(user);
    let group_id = scalar(group);
    if text_out.trim().is_empty() {
        return None;
    }
    // Keep generated text strictly in the text portion of the CQ message.
    // Only the validated sender identifier can construct a mention segment.
    let clean = text_out
        .trim()
        .replace('&', "&amp;")
        .replace('[', "&#91;")
        .replace(']', "&#93;");
    let message = if mention && !uid.is_empty() && uid.bytes().all(|b| b.is_ascii_digit()) {
        format!("[CQ:at,qq={uid}] {clean}")
    } else {
        clean
    };
    let (action, params) =
        if text(&raw["message_type"]).eq_ignore_ascii_case("group") && !group_id.is_empty() {
            (
                "send_group_msg",
                json!({"group_id":group,"message":message}),
            )
        } else if !uid.is_empty() {
            (
                "send_private_msg",
                json!({"user_id":user,"message":message}),
            )
        } else {
            return None;
        };
    Some(json!({"action":action,"params":params,"echo":Uuid::new_v4().simple().to_string()}))
}

fn transient(ctx: &Context, event: &Value, permit: &crate::Permit) {
    let body = external::preview(text(&event["text"]));
    if body.is_empty() {
        return;
    }
    let sender = text(&event["sender_name"]);
    let label = text(&event["thread_name"]);
    let overlay = json!({
        "source":"qq","state":"stream","mode":"replace",
        "title": if label.is_empty() { ctx.tr("ChatIntegration.overlay_new_message","新消息") } else { label.to_owned() },
        "text": if sender.is_empty() { body } else { format!("{sender}: {body}") },
        "action":"surprised","ttl_ms":9000,"anchor_to_pet":true,
    });
    if !ctx.broadcast("CHAT_EVENT", &overlay, permit) {
        tracing::warn!("NapCat overlay rejected");
    }
}

struct Route {
    cfg: Arc<Value>,
    permit: crate::Permit,
}

impl Route {
    fn current(ctx: &Context) -> Self {
        let cfg = ctx.settings.borrow();
        Self {
            cfg: cfg.clone(),
            permit: ctx.routes.napcat.issue(),
        }
    }

    fn active(&self, ctx: &Context) -> bool {
        !ctx.stopped() && self.permit.valid()
    }
}

async fn retention(ctx: &Context, route: &Route, startup: bool) -> pet_db::Result<()> {
    if startup {
        ctx.store
            .call_if(&route.permit, "prune_external_group_chat_limit", json!({}))
            .await?;
    }
    let cfg = &route.cfg;
    for (kind, default) in [("group", 7), ("private", 30)] {
        if text(&cfg[format!("napcat_{kind}_retention_mode")]).eq_ignore_ascii_case("auto") {
            let days = number(&cfg[format!("napcat_{kind}_retention_days")], default);
            ctx.store
                .call_if(
                    &route.permit,
                    "purge_external_chat_older_than",
                    json!({"days":days,"chat_type":kind}),
                )
                .await?;
        }
    }
    Ok(())
}

struct Outbound {
    action: Value,
    text: String,
    character: String,
}

async fn prepare(ctx: &Context, route: &Route, event: Value) -> Option<Outbound> {
    let raw = &event["raw_event"];
    let snapshot = ctx.cfg();
    let cfg = snapshot.as_ref();
    if !route.active(ctx) || !should_reply(cfg, raw) {
        return None;
    }
    if ["llm_api_url", "llm_api_key", "llm_model_id"]
        .iter()
        .any(|&k| text(&cfg[k]).is_empty())
    {
        return None;
    }
    let character = std::iter::once(text(&cfg["napcat_reply_character"]))
        .chain(
            cfg["models"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|m| text(&m["character"])),
        )
        .chain(std::iter::once(text(&cfg["character"])))
        .find(|s| !s.is_empty())?;
    if ctx.agent.system_prompt(cfg, character).is_empty() {
        return None;
    }
    // Never perform an unscoped database read or include another thread's
    // messages in an external prompt. Notification-only policy never opens
    // the database solely to recover private history.
    let history = if should_save(cfg, &event) {
        ctx.store.call_if(&route.permit,"external_chat_context_text",json!({
            "platform":event["platform"],"thread_id":event["thread_id"],"chat_type":event["chat_type"],
            "limit_messages":6,"limit_threads":4
        })).await.unwrap_or(Value::Null)
    } else {
        Value::Null
    };
    if !route.active(ctx) {
        return None;
    }
    let reply = match ctx
        .agent
        .external(cfg, character, &event, text(&history))
        .await
    {
        Ok(reply) => reply,
        Err(_) => {
            tracing::warn!("NapCat model request failed");
            return None;
        }
    };
    let action = reply_action(
        raw,
        &reply.text,
        cfg["napcat_reply_mention_sender"] != false,
    )?;
    Some(Outbound {
        action,
        text: reply.text,
        character: character.into(),
    })
}

async fn ingest(
    ctx: &Context,
    route: &Route,
    mut incoming: mpsc::Receiver<Value>,
    jobs: mpsc::Sender<Value>,
) {
    let cfg = &route.cfg;
    while let Some(event) = incoming.recv().await {
        if !route.active(ctx) {
            return;
        }
        let reply = should_reply(cfg, &event["raw_event"]);
        if should_save(cfg, &event) {
            let duplicate = match external::store(ctx, event.clone(), &route.permit).await {
                Ok(row) => row["duplicate"] == true,
                Err(_) => {
                    tracing::warn!("NapCat database write failed");
                    continue;
                }
            };
            if !route.active(ctx) {
                return;
            }
            if retention(ctx, route, false).await.is_err() {
                tracing::warn!("NapCat retention failed");
            }
            if duplicate {
                continue;
            }
        } else {
            transient(ctx, &event, &route.permit);
        }
        if reply && jobs.send(event).await.is_err() {
            return;
        }
    }
}

async fn generate(
    ctx: &Context,
    route: &Route,
    mut jobs: mpsc::Receiver<Value>,
    replies: mpsc::Sender<Outbound>,
    budget: Duration,
) {
    let mut work = FuturesUnordered::new();
    loop {
        tokio::select! {
            job = jobs.recv(), if work.len() < 4 => {
                let Some(event) = job else { return; };
                work.push(timeout(budget,prepare(ctx,route,event)));
            }
            Some(result) = work.next(), if !work.is_empty() => match result {
                Ok(Some(out)) => if replies.send(out).await.is_err() { return; },
                Ok(None) => (),
                Err(_) => tracing::warn!("NapCat reply deadline elapsed"),
            },
        }
    }
}

async fn deliver<S: futures_util::Sink<Message> + Unpin>(
    ctx: &Context,
    route: &Route,
    write: &mut S,
    reply: Outbound,
) -> bool {
    if !route.active(ctx) {
        return false;
    }
    let message = Message::Text(reply.action.to_string().into());
    if !matches!(
        timeout(Duration::from_secs(5), write.send(message)).await,
        Ok(Ok(()))
    ) {
        return false;
    }
    if !route.active(ctx) {
        return false;
    }
    let overlay = json!({
        "source":"napcat","state":"stream","mode":"replace",
        "title":ctx.tr("ChatIntegration.napcat_reply_title","已回复 QQ"),
        "text":reply.text,"action":"smile","ttl_ms":9000,
        "anchor_to_pet":true,"character":reply.character,
    });
    if !ctx.reliable("CHAT_EVENT", &overlay, &route.permit).await {
        tracing::warn!("NapCat reply overlay rejected");
    }
    true
}

async fn session(ctx: &Context, route: &Route, request: Request) {
    let options = WebSocketConfig::default()
        .max_message_size(Some(MAX_MESSAGE))
        .max_frame_size(Some(MAX_MESSAGE));
    let connect = connect_async_with_config(request, Some(options), true);
    let Ok(Ok((stream, _))) = timeout(Duration::from_secs(15), connect).await else {
        tracing::warn!("NapCat connection failed");
        return;
    };
    let (mut write, mut read) = stream.split();
    let (input, incoming) = mpsc::channel(16);
    let (jobs, queue) = mpsc::channel(16);
    let (output, mut replies) = mpsc::channel::<Outbound>(4);
    // The connection, reader, writer and reply futures share a lexical
    // lifetime. A receive failure immediately revokes permission to send.
    let receiver = async {
        while let Some(Ok(message)) = read.next().await {
            match message {
                Message::Close(_) => break,
                Message::Text(data) => {
                    if let Some(event) = from_wire(&data) {
                        if input.send(event).await.is_err() {
                            break;
                        }
                    }
                }
                _ => (),
            }
        }
    };
    let writer = async {
        while let Some(reply) = replies.recv().await {
            if !deliver(ctx, route, &mut write, reply).await {
                return;
            }
        }
    };
    tokio::select! {
        biased;
        _ = receiver => (),
        _ = ingest(ctx,route,incoming,jobs) => (),
        _ = generate(ctx,route,queue,output,REQUEST_TIMEOUT) => (),
        _ = writer => (),
    }
}

async fn connected(ctx: &Context, route: &Route) {
    let cfg = &route.cfg;
    if cfg["napcat_enabled"] != true || text(&cfg["napcat_ws_url"]).is_empty() {
        return;
    }
    if retention(ctx, route, true).await.is_err() {
        tracing::warn!("NapCat startup retention failed");
    }
    while route.active(ctx) {
        let Some(req) = request(cfg) else {
            tracing::warn!("NapCat configuration rejected");
            return;
        };
        session(ctx, route, req).await;
        sleep(RECONNECT).await;
    }
}

pub(crate) async fn supervise(ctx: Context) {
    let mut settings = ctx.settings.clone();
    loop {
        settings.borrow_and_update();
        let route = Route::current(&ctx);
        let refresh = async {
            while settings.changed().await.is_ok() {
                if !route.permit.valid() || changed(&route.cfg, &settings.borrow()) {
                    return true;
                }
            }
            false
        };
        tokio::pin!(refresh);
        tokio::select! {
            biased;
            modified = &mut refresh => if !modified { return; },
            _ = connected(&ctx,&route) => if !refresh.await { return; },
        }
    }
}

#[cfg(test)]
mod lifecycle;

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn suppress_mine_and_require_addressed_group_messages() {
        assert!(from_wire(
            r#"{"post_type":"message","self_id":12,"user_id":"12","message":"self"}"#
        )
        .is_none());
        assert!(from_wire(r#"{"retcode":0,"echo":"hello"}"#).is_none());
        let cfg = json!({"napcat_auto_reply_enabled":true,"napcat_save_policy":"private_only"});
        let event = json!({"message_type":"group","self_id":42,"raw_message":"[CQ:at,qq=420]"});
        assert!(!should_reply(&cfg, &event));
        let addressed = json!({"message_type":"group","self_id":42,"raw_message":"[CQ:at,qq=42]"});
        assert!(should_reply(&cfg, &addressed));
        assert!(!should_save(&cfg, &json!({"chat_type":"group"})));
        assert!(should_save(&cfg, &json!({"chat_type":"private"})));
    }
    #[test]
    fn access_token_in_both_locations_and_escaped_reply() {
        let req=request(&json!({"napcat_ws_url":"ws://localhost/ws?user=1&access_token=old","napcat_access_token":"a+b"})).unwrap();
        assert_eq!(req.headers()["authorization"], "Bearer a+b");
        assert_eq!(req.uri().query(), Some("user=1&access_token=a%2Bb"));
        let msg = reply_action(
            &json!({"user_id":2,"group_id":3,"message_type":"group"}),
            "[CQ:image] hello",
            true,
        )
        .unwrap();
        assert_eq!(msg["action"], "send_group_msg");
        assert_eq!(
            msg["params"]["message"],
            "[CQ:at,qq=2] &#91;CQ:image&#93; hello"
        );
    }
}
