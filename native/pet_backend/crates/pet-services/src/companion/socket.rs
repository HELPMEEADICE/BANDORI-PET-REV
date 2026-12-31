use super::{
    auth::{self, Login},
    hub::{Hub, Push, Session},
    protocol::response,
    Result,
};
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::{net::IpAddr, sync::Arc, time::Duration};
use tokio::{
    net::TcpStream,
    time::{interval_at, sleep_until, timeout, Instant, MissedTickBehavior},
};
use tokio_rustls::{server::TlsStream, TlsAcceptor};
use tokio_tungstenite::{
    accept_hdr_async_with_config,
    tungstenite::{
        handshake::server::{Callback, ErrorResponse, Request, Response},
        http::StatusCode,
        protocol::{CloseFrame, WebSocketConfig},
        Message,
    },
    WebSocketStream,
};

type Socket = WebSocketStream<TlsStream<TcpStream>>;
const MAX: usize = 64 * 1024;
const PING: Duration = Duration::from_secs(20);
const IDLE: Duration = Duration::from_secs(65);

struct Upgrade<'a>(&'a mut Login);
impl Callback for Upgrade<'_> {
    fn on_request(
        self,
        req: &Request,
        accept: Response,
    ) -> std::result::Result<Response, ErrorResponse> {
        if req.uri().path() != "/v1/ws" || req.headers().contains_key("origin") {
            let mut error = ErrorResponse::new(None);
            *error.status_mut() = if req.headers().contains_key("origin") {
                StatusCode::FORBIDDEN
            } else {
                StatusCode::NOT_FOUND
            };
            return Err(error);
        }
        *self.0 = Login::headers(req.headers());
        Ok(accept)
    }
}

async fn send(ws: &mut Socket, message: Message) -> Result<()> {
    timeout(Duration::from_secs(4), ws.send(message))
        .await
        .map_err(|_| "TIMEOUT")?
        .map_err(|_| "CLOSED")
}
async fn packet(ws: &mut Socket, data: Value) -> Result<()> {
    let text = data.to_string();
    if text.len() > 8 * 1024 * 1024 {
        return Err("MESSAGE_TOO_LARGE");
    }
    send(ws, Message::Text(text.into())).await
}
async fn event(ws: &mut Socket, session: &Session, name: &str, data: &Value) -> Result<()> {
    if !session.current() {
        return Err("REVOKED");
    }
    if !session.available()
        && !(matches!(name, "session.hello" | "profile.changed")
            && data["profileAvailable"] == false)
    {
        return Err("PROFILE_UNAVAILABLE");
    }
    packet(
        ws,
        json!({"v":1,"seq":session.hub.next_event(),"event":name,"data":data}),
    )
    .await
}

async fn upgrade(socket: TcpStream, tls: TlsAcceptor) -> Result<(Socket, Login)> {
    let _ = socket.set_nodelay(true);
    let socket = tls.accept(socket).await.map_err(|_| "TLS")?;
    let opts = WebSocketConfig::default()
        .read_buffer_size(8192)
        .write_buffer_size(16384)
        .max_write_buffer_size(9 * 1024 * 1024)
        .max_message_size(Some(MAX))
        .max_frame_size(Some(MAX));
    let mut login = Login::Rejected;
    let ws = accept_hdr_async_with_config(socket, Upgrade(&mut login), Some(opts))
        .await
        .map_err(|_| "HANDSHAKE")?;
    Ok((ws, login))
}

pub(super) async fn serve(socket: TcpStream, ip: IpAddr, hub: Arc<Hub>, tls: TlsAcceptor) {
    let Ok(Ok((mut ws, login))) = timeout(Duration::from_secs(5), upgrade(socket, tls)).await
    else {
        return;
    };
    if !hub.active() {
        return;
    }
    let code = if matches!(login, Login::Pair) {
        pairing(&mut ws, &hub, ip).await
    } else if let Some(device) = login.authenticate(&hub.ctx).await {
        let Ok(mut session) = hub.listen(device) else {
            return;
        };
        let result = authenticated(&mut ws, &mut session).await;
        let close = *session.close.borrow();
        if close != 0 {
            close
        } else if !session.current() {
            4003
        } else {
            result.unwrap_or(1011)
        }
    } else {
        4003
    };
    let reason = match code {
        4001 => "replaced",
        4003 => "authentication failed",
        1000 => "reconnect authenticated",
        1001 => "server shutdown",
        1013 => "busy",
        _ => "unavailable",
    };
    let _ = timeout(
        Duration::from_millis(500),
        ws.close(Some(CloseFrame {
            code: code.into(),
            reason: reason.into(),
        })),
    )
    .await;
}

async fn pairing(ws: &mut Socket, hub: &Hub, ip: IpAddr) -> u16 {
    while hub.active() {
        let Ok(Some(Ok(message))) = timeout(IDLE, ws.next()).await else {
            return 1001;
        };
        let Message::Text(raw) = message else {
            if message.is_close() {
                return 1001;
            }
            continue;
        };
        let payload = serde_json::from_str::<Value>(&raw);
        let (id, result) = match payload {
            Err(_) => (Value::Null, Err("INVALID_JSON")),
            Ok(msg) => {
                let result = if msg["v"] != 1 || msg["method"] != "pair.request" {
                    Err("AUTH_REQUIRED")
                } else if !hub.allow_pair(ip) {
                    Err("RATE_LIMITED")
                } else if !hub.active() {
                    Err("UNAVAILABLE")
                } else {
                    auth::pair(&hub.ctx, &msg["params"]).await
                };
                (msg["id"].clone(), result)
            }
        };
        let success = result.is_ok();
        if packet(ws, response(&id, result)).await.is_err() {
            return 1001;
        }
        if success {
            return 1000;
        }
    }
    1001
}

async fn welcome(ws: &mut Socket, session: &Session) -> Result<bool> {
    let hello = session.hello().await?;
    event(ws, session, "session.hello", &hello).await?;
    let available = hello["profileAvailable"] == true;
    session.ready(available);
    Ok(available)
}

async fn authenticated(ws: &mut Socket, session: &mut Session) -> Result<u16> {
    let mut settings = session.hub.ctx.settings.clone();
    let mut available = welcome(ws, session).await?;
    let mut heartbeat = interval_at(Instant::now() + PING, PING);
    heartbeat.set_missed_tick_behavior(MissedTickBehavior::Skip);
    let mut deadline = Instant::now() + IDLE;
    while session.current() {
        tokio::select! {
            biased;
            _=session.close.changed()=>break,
            result=settings.changed()=>{
                if result.is_err()||!session.current(){break;}
                if session.available()!=available{
                    if available{
                        session.ready(false);
                        while session.events.try_recv().is_ok(){}
                        event(ws,session,"profile.changed",&json!({"profileAvailable":false})).await?;
                        available=false;
                    }else{available=welcome(ws,session).await?;}
                }
            },
            _=sleep_until(deadline)=>return Ok(1001),
            _=heartbeat.tick()=>send(ws,Message::Ping(Vec::new().into())).await?,
            item=session.events.recv()=>{
                let Some(item)=item else{break;};
                if session.available(){push(ws,session,item).await?;}
            },
            item=ws.next()=>{
                let Some(Ok(message))=item else{return Ok(1001);};
                deadline=Instant::now()+IDLE;
                match message{
                    Message::Text(raw)=>{
                        let response=if let Ok(payload)=serde_json::from_str::<Value>(&raw){
                            let result=session.request(&payload).await;
                            if !session.current(){break;}
                            let result=if result.is_ok()&&!session.available(){Err("PROFILE_UNAVAILABLE")}else{result};
                            response(&payload["id"],result)
                        }else{response(&Value::Null,Err("INVALID_JSON"))};
                        packet(ws,response).await?;
                    },
                    Message::Close(_)=>return Ok(1001),
                    Message::Ping(_)=>{timeout(Duration::from_secs(4),ws.flush()).await.map_err(|_|"TIMEOUT")?.map_err(|_|"CLOSED")?;},
                    _=>(),
                }
            }
        }
    }
    Ok(1001)
}

async fn push(ws: &mut Socket, session: &Session, item: Push) -> Result<()> {
    match item {
        Push::Update(_, _, permit) if !permit.valid() => Ok(()),
        Push::Update(name, data, _) => event(ws, session, name, &data).await,
        Push::Speech(data) => {
            if !data.permit.valid()
                || session.hub.ctx.cfg()["tts_enabled"] != true
                || !session.hub.current_audio(data.sequence)
            {
                return Ok(());
            }
            event(ws, session, "tts.started", &data.started).await?;
            for frame in data.frames() {
                if !data.permit.valid()
                    || !session.available()
                    || session.hub.ctx.cfg()["tts_enabled"] != true
                {
                    return Ok(());
                }
                if !session.hub.current_audio(data.sequence) {
                    break;
                }
                send(ws, Message::Binary(frame.into())).await?;
            }
            if !data.permit.valid() {
                return Ok(());
            }
            event(
                ws,
                session,
                "tts.finished",
                &json!({"sequence":data.sequence}),
            )
            .await
        }
    }
}
