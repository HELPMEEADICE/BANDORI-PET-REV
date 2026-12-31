use super::*;
mod lifecycle;
use crate::{test_support::Host, Event};
use base64::{engine::general_purpose::STANDARD, Engine};
use futures_util::{SinkExt, StreamExt};
use std::{fs, path::Path, sync::Arc};
use tokio::{net::TcpStream, task::JoinHandle};
use tokio_rustls::{
    client::TlsStream,
    rustls::{
        pki_types::{pem::PemObject, CertificateDer, ServerName},
        ClientConfig, RootCertStore,
    },
    TlsConnector,
};
use tokio_tungstenite::{
    client_async,
    tungstenite::{client::IntoClientRequest, Error, Message},
    WebSocketStream,
};

type Client = WebSocketStream<TlsStream<TcpStream>>;
const DEVICE: &str = "7658373a-48ef-40fb-8178-5c8115f4cb23";
const SECOND: &str = "0dfd16d6-4bec-4b27-8da9-985ef89857eb";
const CREDENTIAL: &str = "test-authorized-only-for-the-loopback-server";
const TOKEN: &str = "synthetic-one-time-pairing-token";
const TIMEOUT: Duration = Duration::from_secs(5);

fn device(id: &str) -> Value {
    json!({"id":id,"name":"test","credential_hash":auth::hash(CREDENTIAL),"profile_key":"alpha"})
}
fn bootstrap() -> Value {
    json!({"v":1,"id":"pair","method":"pair.request","params":{"deviceId":DEVICE,
        "deviceName":"测试","credential":CREDENTIAL,"token":TOKEN}})
}

/// Use actual TLS and protocol framing. Only PCM decoding is substituted
/// so these tests do not require a machine-installed libsndfile.
fn fixture_decoder(
    _root: &Path,
    bytes: &[u8],
) -> std::result::Result<pet_audio::DecodedAudio, String> {
    if bytes != b"RIFFtestWAVE" {
        return Err("invalid fixture".into());
    }
    let mut samples = vec![-1., 0., 1.];
    samples.resize(16385, 0.);
    Ok(pet_audio::DecodedAudio {
        sample_rate: 16_000,
        channels: 1,
        samples,
    })
}

struct Fixture {
    ctx: Context,
    tx: watch::Sender<Arc<Value>>,
    endpoint: Endpoint,
    connector: TlsConnector,
    rpc: mpsc::Receiver<(String, String, Value)>,
    frames: mpsc::Sender<Value>,
    signal: watch::Sender<bool>,
    server: JoinHandle<Result<()>>,
    main: JoinHandle<()>,
}

impl Fixture {
    async fn new(paired: bool) -> Self {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let devices = if paired {
            vec![device(DEVICE), device(SECOND)]
        } else {
            vec![]
        };
        let mut host = Host::new(
            json!({
                "active_user_profile":"alpha","user_profiles":[{"key":"alpha"},{"key":"beta"}],
                "companion_enabled":true,"companion_instance_id":Uuid::new_v4().to_string(),
                "companion_paired_devices":devices,"companion_port":port,"companion_device_name":"局域网 A",
                "companion_pairing_token_hash":auth::hash(TOKEN),"companion_pairing_profile_key":"alpha",
                "companion_pairing_expires_at":chrono::Utc::now().timestamp_millis()+60_000,"tts_enabled":true,
            }),
            Value::Null,
        );
        let ctx = host.ctx.clone();
        let tx = host.settings.clone();
        let endpoint = Endpoint::load(&ctx, &ctx.cfg()).await.unwrap();
        let tls = identity::load(&ctx.data, &endpoint).unwrap();
        let path = ctx.data.join("companion/identity-cert.pem");
        let crt = CertificateDer::from_pem_file(&path).unwrap();
        identity::load(&ctx.data, &endpoint).unwrap();
        assert_eq!(CertificateDer::from_pem_file(&path).unwrap(), crt);
        let mut roots = RootCertStore::empty();
        roots.add(crt).unwrap();
        let client = ClientConfig::builder_with_provider(identity::provider())
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_root_certificates(roots)
            .with_no_client_auth();
        let connector = TlsConnector::from(Arc::new(client));
        let (events, mut messages) = mpsc::channel(8);
        let (signal, stop) = watch::channel(false);
        let config = endpoint.clone();
        let service = ctx.clone();
        let server = tokio::spawn(async move {
            run(
                service,
                config,
                listener,
                tls,
                &mut messages,
                fixture_decoder,
                stop,
            )
            .await
        });
        let (capture, rpc) = mpsc::channel(30);
        let main =
            tokio::spawn(async move {
                while let Some(event) = host.events.recv().await {
                    match event {
                        Event::Patch {
                            permit,
                            expected,
                            changes,
                            reply,
                        } => {
                            assert!(!changes.to_string().contains(CREDENTIAL));
                            assert!(!changes.to_string().contains(TOKEN));
                            let _ = reply.send(permit.valid() && host.patch(&expected, &changes));
                        }
                        Event::Chat {
                            source,
                            method,
                            params,
                            reply,
                            permit,
                        } => {
                            if !permit.valid() {
                                continue;
                            }
                            if source != "android:state" {
                                capture.try_send((source, method.clone(), params)).unwrap();
                            }
                            let _=reply.send(Ok(if method=="state.get"{
                            json!({"mode":"private","conversationId":"3","streamingText":"test"})
                        }else{json!({"accepted":true})}));
                        }
                        _ => panic!("unexpected host operation"),
                    }
                }
            });
        Self {
            ctx,
            tx,
            endpoint,
            connector,
            rpc,
            frames: events,
            signal,
            server,
            main,
        }
    }

    async fn connect(
        &self,
        device: Option<&str>,
        credential: &str,
        origin: bool,
    ) -> std::result::Result<Client, Error> {
        let socket = TcpStream::connect(("127.0.0.1", self.endpoint.port))
            .await
            .unwrap();
        let name = ServerName::try_from(self.endpoint.hostname()).unwrap();
        let tls = self.connector.connect(name, socket).await.unwrap();
        let mut req = "wss://localhost/v1/ws".into_client_request().unwrap();
        if let Some(id) = device {
            req.headers_mut()
                .insert("X-Bandori-Device", id.parse().unwrap());
            req.headers_mut().insert(
                "Authorization",
                format!("Bearer {credential}").parse().unwrap(),
            );
        }
        if origin {
            req.headers_mut()
                .insert("Origin", "https://example.invalid".parse().unwrap());
        }
        client_async(req, tls).await.map(|(client, _)| client)
    }

    async fn client(&self, id: &str) -> Client {
        let mut client = self.connect(Some(id), CREDENTIAL, false).await.unwrap();
        let msg = read(&mut client).await;
        assert_eq!(msg["event"], "session.hello");
        assert_eq!(msg["data"]["profileAvailable"], true);
        assert_eq!(msg["data"]["state"]["mode"], "private");
        assert_eq!(msg["data"]["capabilities"]["webSearch"], false);
        for key in ["tts", "actions", "memory", "relationship"] {
            assert_eq!(msg["data"]["capabilities"][key], true);
        }
        client
    }

    async fn stop(self) {
        self.signal.send(true).unwrap();
        timeout(TIMEOUT, self.server)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        self.main.abort();
        if let Err(e) = self.main.await {
            assert!(e.is_cancelled());
        }
    }
}

async fn send(ws: &mut Client, data: Value) {
    ws.send(Message::Text(data.to_string().into()))
        .await
        .unwrap();
}
async fn frame(ws: &mut Client) -> Message {
    timeout(TIMEOUT, ws.next()).await.unwrap().unwrap().unwrap()
}
async fn read(ws: &mut Client) -> Value {
    let message = frame(ws).await;
    serde_json::from_str(message.to_text().unwrap()).unwrap()
}
async fn until(ws: &mut Client, key: &str, name: &str) -> Value {
    for _ in 0..12 {
        let packet = read(ws).await;
        if packet[key] == name {
            return packet;
        }
        assert!(matches!(
            packet["event"].as_str(),
            Some("state.changed" | "generation.delta")
        ));
    }
    panic!("no matching companion packet");
}
async fn closed(ws: &mut Client, code: u16) {
    for _ in 0..10 {
        match frame(ws).await {
            Message::Close(Some(frame)) => {
                assert_eq!(u16::from(frame.code), code);
                return;
            }
            Message::Text(raw) => {
                let packet: Value = serde_json::from_str(&raw).unwrap();
                assert!(matches!(
                    packet["event"].as_str(),
                    Some("state.changed" | "generation.delta")
                ));
            }
            _ => panic!("unexpected packet before close"),
        }
    }
    panic!("socket remained open");
}

#[tokio::test]
async fn pinned_wss_pair_replay_rate_limit_and_revoke() {
    let fixture = Fixture::new(false).await;
    let error = fixture.connect(None, "", true).await.unwrap_err();
    assert!(matches!(error,Error::Http(r) if r.status()==403));
    let mut unauthorized = fixture
        .connect(Some(DEVICE), CREDENTIAL, false)
        .await
        .unwrap();
    closed(&mut unauthorized, 4003).await;
    let mut pair = fixture.connect(None, "", false).await.unwrap();
    send(&mut pair, json!({"v":1,"method":"state.get"})).await;
    assert_eq!(read(&mut pair).await["error"]["code"], "AUTH_REQUIRED");
    send(&mut pair, bootstrap()).await;
    assert_eq!(
        read(&mut pair).await["result"],
        json!({"deviceId":DEVICE,"profileKey":"alpha","reconnect":true})
    );
    closed(&mut pair, 1000).await;
    assert_eq!(fixture.ctx.cfg()["companion_pairing_token_hash"], "");
    let mut replay = fixture.connect(None, "", false).await.unwrap();
    for attempt in 0..5 {
        send(&mut replay, bootstrap()).await;
        assert_eq!(
            read(&mut replay).await["error"]["code"],
            if attempt < 4 {
                "PAIRING_EXPIRED"
            } else {
                "RATE_LIMITED"
            }
        );
    }
    let mut wrong = fixture.connect(Some(DEVICE), "wrong", false).await.unwrap();
    closed(&mut wrong, 4003).await;
    let mut client = fixture.client(DEVICE).await;
    let mut replacement = fixture.client(DEVICE).await;
    closed(&mut client, 4001).await;
    fixture
        .tx
        .send_modify(|v| Arc::make_mut(v)["companion_paired_devices"] = json!([]));
    closed(&mut replacement, 4003).await;
    fixture.stop().await;
}

#[tokio::test]
async fn rapid_repair_cannot_restore_the_old_login_or_disconnect_a_second_device() {
    let mut fixture = Fixture::new(true).await;
    let mut first = fixture.client(DEVICE).await;
    let mut other = fixture.client(SECOND).await;
    for _ in 0..2 {
        fixture.rpc.recv().await.unwrap();
    }
    let old = fixture.ctx.cfg();
    let mut removed = (*old).clone();
    removed["companion_paired_devices"]
        .as_array_mut()
        .unwrap()
        .retain(|device| device["id"] != DEVICE);
    fixture.ctx.routes.reload(&fixture.tx, removed);
    fixture.ctx.routes.reload(&fixture.tx, (*old).clone());
    closed(&mut first, 4003).await;
    send(
        &mut other,
        json!({"v":1,"id":"second","method":"state.get"}),
    )
    .await;
    let reply = until(&mut other, "id", "second").await;
    assert_eq!(reply["result"]["mode"], "private");
    let (source, method, _) = fixture.rpc.recv().await.unwrap();
    assert_eq!(
        (source, method),
        (format!("android:{SECOND}"), "state.get".to_owned())
    );
    let _replacement = fixture.client(DEVICE).await;
    fixture.stop().await;
}

#[tokio::test]
async fn profile_switch_cuts_off_history_and_resends_hello() {
    let mut fixture = Fixture::new(true).await;
    let mut client = fixture.client(DEVICE).await;
    let (source, method, params) = fixture.rpc.recv().await.unwrap();
    assert_eq!(source, format!("android:{DEVICE}"));
    assert_eq!(method, "state.get");
    assert_eq!(params, json!({"_profile":"alpha"}));
    assert_eq!(
        until(&mut client, "event", "generation.delta").await["data"]["text"],
        "test"
    );
    fixture
        .tx
        .send_modify(|v| Arc::make_mut(v)["active_user_profile"] = json!("beta"));
    assert_eq!(
        until(&mut client, "event", "profile.changed").await["data"]["profileAvailable"],
        false
    );
    send(
        &mut client,
        json!({"v":1,"id":"denied","method":"history.list"}),
    )
    .await;
    assert_eq!(
        read(&mut client).await["error"]["code"],
        "PROFILE_UNAVAILABLE"
    );
    assert!(fixture.rpc.try_recv().is_err());
    fixture
        .tx
        .send_modify(|v| Arc::make_mut(v)["active_user_profile"] = json!("alpha"));
    assert_eq!(
        until(&mut client, "event", "session.hello").await["data"]["profileAvailable"],
        true
    );
    fixture.stop().await;
}

#[tokio::test]
async fn stream_is_bound_to_origin_and_framed_in_order() {
    let mut fixture = Fixture::new(true).await;
    let mut origin = fixture.client(DEVICE).await;
    let mut other = fixture.client(SECOND).await;
    for _ in 0..2 {
        fixture.rpc.recv().await.unwrap();
    }
    for malformed in [true, false] {
        send(&mut origin,json!({"v":1,"id":"send","method":"chat.send","params":{
            "text":" hello ","attachments":[1],"_profile":"guest","_stream":"fake","origin":"tool"
        }})).await;
        assert_eq!(
            until(&mut origin, "id", "send").await["result"]["accepted"],
            true
        );
        let (_, method, params) = fixture.rpc.recv().await.unwrap();
        let stream = params["_stream"].as_str().unwrap();
        let uuid = Uuid::parse_str(stream).unwrap();
        assert_eq!(method, "chat.send");
        assert_eq!(
            params,
            json!({"text":"hello","_profile":"alpha","_stream":stream})
        );
        for (i, bytes) in [b"RIFFtest".as_slice(), b"WAVE"].into_iter().enumerate() {
            fixture
                .frames
                .send(json!({"stream":stream,"part":if malformed{2}else{i},
                "bytes":STANDARD.encode(bytes),"last":i==1,"character":"one","deviceId":SECOND}))
                .await
                .unwrap();
        }
        if malformed {
            assert_eq!(
                until(&mut origin, "event", "tts.error").await["data"]["message"],
                "TTS_UNAVAILABLE"
            );
            continue;
        }
        let start = until(&mut origin, "event", "tts.started").await;
        assert_eq!(start["data"]["streamId"], stream);
        assert_eq!(start["data"]["sampleRate"], 16_000);
        for i in 0..2u32 {
            let Message::Binary(frame) = frame(&mut origin).await else {
                panic!("missing binary payload");
            };
            assert_eq!(&frame[..6], b"BPAT\x01\x01");
            assert_eq!(&frame[6..22], uuid.as_bytes());
            assert_eq!(&frame[22..26], &i.to_be_bytes());
            if i == 0 {
                assert_eq!(&frame[26..32], &[1, 128, 0, 0, 255, 127]);
                assert_eq!(frame.len(), 32768 + 26);
            } else {
                assert_eq!(frame.len(), 28);
            }
        }
        assert_eq!(read(&mut origin).await["event"], "tts.finished");
    }
    // Only the regular state events may precede this response on device 2.
    send(&mut other, json!({"v":1,"id":"other","method":"state.get"})).await;
    assert_eq!(until(&mut other, "id", "other").await["ok"], true);
    fixture.stop().await;
}

#[test]
fn incomplete_identity_does_not_replace_existing_certificate() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("companion");
    fs::create_dir(&root).unwrap();
    let path = root.join("identity-cert.pem");
    fs::write(&path, b"orphaned").unwrap();
    let endpoint = Endpoint {
        permit: crate::Authority::default().issue(),
        port: 38474,
        name: "sample".into(),
        id: Uuid::new_v4().to_string(),
    };
    assert!(identity::load(dir.path(), &endpoint).is_err());
    assert_eq!(fs::read(&path).unwrap(), b"orphaned");
    assert!(!root.join("identity-key.pem").exists());
}

#[tokio::test]
async fn replay_forwards_only_the_issuing_devices_stream_once() {
    let mut fixture = Fixture::new(true).await;
    let mut origin = fixture.client(DEVICE).await;
    let mut other = fixture.client(SECOND).await;
    for _ in 0..2 {
        fixture.rpc.recv().await.unwrap();
    }
    let fake = Uuid::new_v4().simple().to_string();
    send(
        &mut origin,
        json!({"v":1,"id":"replay","method":"tts.replay","params":{
            "conversationId":2,"messageId":9,"_stream":fake
        }}),
    )
    .await;
    assert_eq!(
        until(&mut origin, "id", "replay").await["result"]["accepted"],
        true
    );
    let (source, method, params) = fixture.rpc.recv().await.unwrap();
    assert_eq!(source, format!("android:{DEVICE}"));
    assert_eq!(method, "tts.replay");
    let stream = params["_stream"].as_str().unwrap();
    assert_eq!(stream.len(), 32);
    assert_ne!(stream, fake);
    assert_eq!(
        params,
        json!({"_profile":"alpha","_stream":stream,"conversationId":2,"messageId":9})
    );
    for (token, part, data) in [
        (fake.as_str(), 0, b"RIFFtest".as_slice()),
        (stream, 0, b"RIFFtest"),
        (stream, 1, b"WAVE"),
        (stream, 1, b"WAVE"),
    ] {
        fixture
            .frames
            .send(json!({"stream":token,"device":SECOND,"character":"a",
            "part":part,"bytes":STANDARD.encode(data),"last":part==1}))
            .await
            .unwrap();
    }
    assert_eq!(
        until(&mut origin, "event", "tts.started").await["data"]["streamId"],
        stream
    );
    for i in 0..2u32 {
        let Message::Binary(packet) = frame(&mut origin).await else {
            panic!("expected PCM")
        };
        assert_eq!(&packet[22..26], &i.to_be_bytes());
    }
    assert_eq!(read(&mut origin).await["event"], "tts.finished");
    for device in [&mut origin, &mut other] {
        send(device, json!({"v":1,"id":"barrier","method":"state.get"})).await;
        assert_eq!(until(device, "id", "barrier").await["ok"], true);
    }
    fixture.stop().await;
}
