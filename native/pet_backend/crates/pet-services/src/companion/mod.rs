//! Opt-in mobile companion over TLS WebSocket. Enabling the listener does
//! not start Chat until a paired device with the active profile requests it.
mod audio;
mod auth;
mod hub;
mod identity;
#[cfg(test)]
pub(crate) use identity::provider as test_provider;
mod protocol;
mod settings;
pub use settings::CompanionSettings;
mod socket;
pub(crate) use auth::ActiveDevices;
pub use protocol::ChatPermit;
#[cfg(test)]
mod tests;

use crate::context::{number, text, Context};
use hub::Hub;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    net::TcpListener,
    sync::{mpsc, oneshot, watch},
    task::{spawn_blocking, JoinSet},
    time::{sleep, timeout},
};
use tokio_rustls::TlsAcceptor;
use uuid::Uuid;
type Result<T> = std::result::Result<T, &'static str>;
const MAX_CLIENTS: usize = 24;

#[derive(Clone)]
struct Endpoint {
    permit: crate::Permit,
    port: u16,
    name: String,
    id: String,
}
impl Endpoint {
    fn short_id(&self) -> &str {
        &self.id[..8]
    }
    fn hostname(&self) -> String {
        format!("bandoripet-{}.local", self.short_id())
    }

    fn port(cfg: &Value) -> u16 {
        match number(&cfg["companion_port"], 38474) {
            0 => 38474,
            n => n.clamp(1024, 65535) as u16,
        }
    }
    fn matches(&self, cfg: &Value) -> bool {
        self.permit.valid()
            && cfg["companion_enabled"] == true
            && self.port == Self::port(cfg)
            && self.id == cfg["companion_instance_id"]
    }
    async fn load(ctx: &Context, cfg: &Value) -> Result<Self> {
        let port = Self::port(cfg);
        let id = Uuid::parse_str(text(&cfg["companion_instance_id"]))
            .unwrap_or_else(|_| Uuid::new_v4())
            .to_string();
        if cfg["companion_instance_id"] != id
            && !ctx
                .patch(
                    cfg,
                    json!({"companion_instance_id":id}),
                    &ctx.routes.companion.issue(),
                )
                .await
        {
            return Err("could not persist companion instance id");
        }
        // Initial ID persistence can replace the endpoint generation. Snapshot
        // the name and its lease together after that write, before TLS work.
        let (current, permit) = {
            let config = ctx.settings.borrow();
            (config.clone(), ctx.routes.companion.issue())
        };
        let name = match text(&current["companion_device_name"]) {
            "" => std::env::var("COMPUTERNAME")
                .or_else(|_| std::env::var("HOSTNAME"))
                .unwrap_or_else(|_| "BandoriPet".into()),
            s => s.to_owned(),
        };
        let name = name[..name.floor_char_boundary(name.len().min(240))].to_owned();
        Ok(Self {
            permit,
            port,
            name,
            id,
        })
    }
}

async fn run(
    ctx: Context,
    endpoint: Endpoint,
    listener: TcpListener,
    tls: TlsAcceptor,
    frames: &mut mpsc::Receiver<Value>,
    decoder: audio::Decoder,
    mut stopped: watch::Receiver<bool>,
) -> Result<()> {
    let mut settings = ctx.settings.clone();
    let initial_name = ctx.cfg()["companion_device_name"].clone();
    let hub = Hub::new(ctx, endpoint);
    let mut clients = JoinSet::new();
    let poll = hub.poll();
    let audio = hub.audio_loop(frames, decoder);
    tokio::pin!(poll, audio);
    let result = loop {
        if !hub.active() || *stopped.borrow() {
            break Ok(());
        }
        tokio::select! {
            _=stopped.changed()=>break Ok(()),
            result=settings.changed()=>{
                if result.is_err()||settings.borrow()["companion_device_name"]!=initial_name{break Ok(());}
            }
            _=&mut poll=>break Err("companion state stream ended"),
            _=&mut audio=>break Ok(()),
            result=listener.accept(),if clients.len()<MAX_CLIENTS=>{
                let Ok((stream,peer))=result else{break Err("companion socket failed");};
                clients.spawn(socket::serve(stream,peer.ip(),hub.clone(),tls.clone()));
            }
            Some(result)=clients.join_next(),if !clients.is_empty()=>{
                if result.is_err(){tracing::warn!("companion session stopped unexpectedly");}
            }
        }
    };
    drop(listener);
    hub.close_all();
    if timeout(Duration::from_millis(500), async {
        while clients.join_next().await.is_some() {}
    })
    .await
    .is_err()
    {
        clients.shutdown().await;
    }
    result
}

async fn bind(addr: std::net::Ipv4Addr, port: u16) -> Result<TcpListener> {
    TcpListener::bind((addr, port))
        .await
        .map_err(|_| "companion port unavailable")
}

/// Keep registration and teardown off the WSS executor. Join work that has
/// started, but withdraw queued registrations as soon as the socket stops.
async fn advertised<T: Send + 'static>(
    register: impl FnOnce() -> Result<T> + Send + 'static,
    serve: impl std::future::Future<Output = Result<()>>,
) -> Result<()> {
    let (start, mut started) = oneshot::channel();
    let registration = spawn_blocking(move || {
        start.send(()).ok()?;
        register().map_err(|reason| tracing::warn!("{reason}")).ok()
    });
    let result = serve.await;
    // Closing the receiver also handles cancellation of advertised itself.
    // A worker which loses this race never attempts to publish on the LAN.
    started.close();
    if started.try_recv().is_err() {
        registration.abort();
        return result;
    }
    match registration.await {
        Ok(Some(value)) => {
            if spawn_blocking(move || drop(value)).await.is_err() {
                tracing::warn!("companion mDNS teardown failed");
            }
        }
        Ok(None) => {}
        Err(_) => tracing::warn!("companion mDNS registration failed"),
    }
    result
}

async fn activate(
    ctx: &Context,
    cfg: &Value,
    frames: &mut mpsc::Receiver<Value>,
    stop: watch::Receiver<bool>,
) -> Result<()> {
    let endpoint = Endpoint::load(ctx, cfg).await?;
    if ctx.stopped() || !endpoint.matches(&ctx.cfg()) {
        return Ok(());
    }
    let dir = ctx.data.clone();
    let identity = endpoint.clone();
    let tls = spawn_blocking(move || identity::load(&dir, &identity))
        .await
        .map_err(|_| "companion TLS initialization failed")??;
    if ctx.stopped() || !endpoint.matches(&ctx.cfg()) {
        return Ok(());
    }
    let listener = bind(std::net::Ipv4Addr::UNSPECIFIED, endpoint.port).await?;
    let service = endpoint.clone();
    let serving = run(
        ctx.clone(),
        endpoint,
        listener,
        tls,
        frames,
        pet_speech::decode_audio,
        stop,
    );
    let owner = ctx.clone();
    advertised(
        move || {
            if owner.stopped() || !service.matches(&owner.cfg()) {
                return Ok(None);
            }
            identity::Advertisement::start(&service).map(Some)
        },
        serving,
    )
    .await
}

pub(super) async fn supervise(
    ctx: Context,
    mut frames: mpsc::Receiver<Value>,
    mut quit: oneshot::Receiver<()>,
) {
    let mut settings = ctx.settings.clone();
    let (stop, signal) = watch::channel(false);
    loop {
        let cfg = settings.borrow_and_update().clone();
        if ctx.stopped() {
            return;
        }
        if cfg["companion_enabled"] != true {
            tokio::select! {
                _=&mut quit=>return,
                result=settings.changed()=>if result.is_err(){return;},
                frame=frames.recv()=>if frame.is_none(){return;},
            }
            continue;
        }
        let listener = activate(&ctx, &cfg, &mut frames, signal.clone());
        tokio::pin!(listener);
        let result = tokio::select! {
            _=&mut quit=>{
                stop.send_replace(true);
                let _=timeout(Duration::from_millis(750),listener).await;
                return;
            }
            result=&mut listener=>result,
        };
        if let Err(reason) = result {
            tracing::warn!("{reason}");
            tokio::select! {
                _=&mut quit=>return,
                result=settings.changed()=>if result.is_err(){return;},
                _=sleep(Duration::from_secs(10))=>(),
            }
        }
    }
}
