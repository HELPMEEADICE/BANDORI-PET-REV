use super::*;
use crate::companion::hub::{Push, Session};

#[test]
fn concurrent_initialization_keeps_one_valid_certificate_and_no_staging_files() {
    let dir = tempfile::tempdir().unwrap();
    let endpoint = Endpoint {
        permit: crate::Authority::default().issue(),
        id: Uuid::new_v4().to_string(),
        port: 38474,
        name: "test".into(),
    };
    let gate = std::sync::Barrier::new(8);
    let cert = dir.path().join("companion/identity-cert.pem");
    std::thread::scope(|scope| {
        let jobs: Vec<_> = (0..8)
            .map(|_| {
                scope.spawn(|| {
                    gate.wait();
                    identity::load(dir.path(), &endpoint).unwrap();
                    fs::read(&cert).unwrap()
                })
            })
            .collect();
        let mut signatures = jobs.into_iter().map(|j| j.join().unwrap());
        let first = signatures.next().unwrap();
        assert!(signatures.all(|pem| pem == first));
    });
    assert_eq!(
        fs::read_dir(dir.path().join("companion")).unwrap().count(),
        2
    );
}

#[tokio::test]
async fn occupied_port_is_an_error_and_reusable_after_close() {
    const LOCALHOST: std::net::Ipv4Addr = std::net::Ipv4Addr::LOCALHOST;
    let occupied = bind(LOCALHOST, 0).await.unwrap();
    let port = occupied.local_addr().unwrap().port();
    assert_eq!(
        bind(LOCALHOST, port).await.unwrap_err(),
        "companion port unavailable"
    );
    drop(occupied);
    drop(bind(LOCALHOST, port).await.unwrap());
}

#[tokio::test]
async fn advertisement_exposes_only_public_instance_name_and_version() {
    let (_host, session) = session().await;
    let endpoint = &session.hub.endpoint;
    let record = identity::Advertisement::info(endpoint).unwrap();
    assert_eq!(record.get_type(), "_bandoripet._tcp.local.");
    assert_eq!(record.get_port(), endpoint.port);
    assert_eq!(record.get_properties().len(), 3);
    assert_eq!(
        record.get_property_val_str("instance"),
        Some(endpoint.id.as_str())
    );
    assert_eq!(
        record.get_property_val_str("name"),
        Some(endpoint.name.as_str())
    );
    assert_eq!(record.get_property_val_str("v"), Some("1"));
}

#[tokio::test]
async fn initial_identity_save_binds_the_endpoint_to_the_new_generation() {
    let mut host = Host::new(
        json!({
            "companion_enabled": true, "companion_instance_id": "",
            "companion_device_name": "new device",
        }),
        Value::Null,
    );
    let ctx = host.ctx.clone();
    let initial = ctx.cfg();
    let (loaded, ()) = tokio::join!(Endpoint::load(&ctx, &initial), async {
        let Event::Patch {
            expected,
            changes,
            permit,
            reply,
        } = host.event().await
        else {
            panic!("initial activation did not request an identity");
        };
        assert_eq!(expected, json!({"companion_instance_id": ""}));
        assert!(permit.valid());
        assert!(host.patch(&expected, &changes));
        assert!(
            !permit.valid(),
            "the ID write itself retires the old generation"
        );
        reply.send(true).unwrap();
    });
    let endpoint = loaded.unwrap();
    assert!(Uuid::parse_str(&endpoint.id).is_ok());
    assert!(endpoint.matches(&ctx.cfg()));
    let reloaded = Endpoint::load(&ctx, &ctx.cfg()).await.unwrap();
    assert_eq!(reloaded.id, endpoint.id);
    assert!(reloaded.matches(&ctx.cfg()));
}

#[tokio::test]
async fn a_renamed_companion_cannot_finish_advertising_an_old_endpoint() {
    let (host, client) = session().await;
    let endpoint = &client.hub.endpoint;
    assert!(endpoint.matches(&host.ctx.cfg()));
    assert!(host.patch(&json!({}), &json!({"companion_device_name":"new device"})));
    assert!(!endpoint.matches(&host.ctx.cfg()));
    assert!(!client.hub.active());
    let replacement = Endpoint::load(&host.ctx, &host.ctx.cfg()).await.unwrap();
    assert_eq!(replacement.name, "new device");
    assert!(replacement.matches(&host.ctx.cfg()));
    assert!(host.patch(&json!({}), &json!({"companion_device_name": endpoint.name})));
    assert!(
        !client.hub.active(),
        "a rapid rename must not restore the old lease"
    );
}

#[test]
fn queued_mdns_registration_cannot_publish_after_the_listener_is_closed() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    runtime.block_on(async {
        let (release, wait) = std::sync::mpsc::sync_channel(1);
        let (ready, occupied) = oneshot::channel();
        let busy = spawn_blocking(move || {
            ready.send(()).unwrap();
            wait.recv_timeout(TIMEOUT).unwrap();
        });
        occupied.await.unwrap();
        let (published, record) = oneshot::channel();
        let result = timeout(
            Duration::from_millis(300),
            advertised(
                move || {
                    let _ = published.send(());
                    Ok(())
                },
                std::future::ready(Ok(())),
            ),
        )
        .await;
        release.send(()).unwrap();
        busy.await.unwrap();
        // Waiting for the sender to drop also drains any late registration.
        let published = timeout(TIMEOUT, record).await.unwrap();
        assert!(published.is_err(), "published after listener cancellation");
        result.unwrap().unwrap();
    });
}

#[tokio::test]
async fn shutdown_waits_for_pending_mdns_and_releases_it_off_the_event_loop() {
    use std::{sync::mpsc as channel, thread};
    struct Published(oneshot::Sender<thread::ThreadId>);
    struct Guard(Option<Published>);
    impl Drop for Guard {
        fn drop(&mut self) {
            if let Some(record) = self.0.take() {
                record.0.send(thread::current().id()).unwrap();
            }
        }
    }
    let runtime = thread::current().id();
    let (begin, entered) = oneshot::channel();
    let (closing, close) = oneshot::channel();
    let (unregister, unregistered) = oneshot::channel();
    let (release, permit) = channel::sync_channel(1);
    let (early, closed) = oneshot::channel();
    let mut server = tokio::spawn(advertised(
        move || {
            begin.send(thread::current().id()).unwrap();
            permit.recv_timeout(TIMEOUT).unwrap();
            Ok(Guard(Some(Published(unregister))))
        },
        async move {
            close.await.unwrap();
            early.send(()).unwrap();
            Ok(())
        },
    ));
    assert_ne!(timeout(TIMEOUT, entered).await.unwrap().unwrap(), runtime);
    closing.send(()).unwrap();
    timeout(TIMEOUT, closed).await.unwrap().unwrap();
    assert!(timeout(Duration::from_millis(60), &mut server)
        .await
        .is_err());
    release.send(()).unwrap();
    timeout(TIMEOUT, server).await.unwrap().unwrap().unwrap();
    assert_ne!(unregistered.await.unwrap(), runtime);
}

fn blocked_decoder(
    root: &Path,
    bytes: &[u8],
) -> std::result::Result<pet_audio::DecodedAudio, String> {
    fs::write(root.join("decoding"), []).unwrap();
    let started = std::time::Instant::now();
    while !root.join("continue").exists() {
        assert!(started.elapsed() < TIMEOUT);
        std::thread::sleep(Duration::from_millis(5));
    }
    fixture_decoder(root, bytes)
}

#[tokio::test]
async fn switch_or_newer_playback_during_decode_suppresses_old_audio() {
    for scenario in [
        "switched",
        "newer",
        "rapid_tts_toggle",
        "rapid_profile_switch",
    ] {
        let (host, mut session) = session().await;
        session.ready(true);
        host.settings
            .send_modify(|v| Arc::make_mut(v)["tts_enabled"] = json!(true));
        let hub = session.hub.clone();
        let pending = audio::Pending::new(&session, hub.next_call()).unwrap();
        let token = pending.token();
        pending.accept();
        let (tx, mut rx) = mpsc::channel(1);
        let decoder = tokio::spawn(async move { hub.audio_loop(&mut rx, blocked_decoder).await });
        tx.send(
            json!({"part":0,"stream":token,"last":true,"bytes":STANDARD.encode(b"RIFFtestWAVE")}),
        )
        .await
        .unwrap();
        drop(tx);
        timeout(TIMEOUT, async {
            while !host.ctx.assets.join("decoding").exists() {
                sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .unwrap();
        if scenario == "switched" {
            host.settings
                .send_modify(|v| Arc::make_mut(v)["active_user_profile"] = json!("beta"));
        } else if scenario.starts_with("rapid_") {
            let old = host.ctx.cfg();
            let mut interim = (*old).clone();
            if scenario == "rapid_tts_toggle" {
                interim["tts_enabled"] = json!(false);
            } else {
                interim["active_user_profile"] = json!("beta");
            }
            host.ctx.routes.reload(&host.settings, interim);
            host.ctx.routes.reload(&host.settings, (*old).clone());
        } else {
            audio::Pending::new(&session, session.hub.next_call())
                .unwrap()
                .accept();
        }
        fs::write(host.ctx.assets.join("continue"), []).unwrap();
        timeout(TIMEOUT, decoder).await.unwrap().unwrap();
        assert!(session.events.try_recv().is_err());
    }
}

async fn session() -> (Host, Session) {
    let mut host = Host::new(
        json!({
            "active_user_profile":"alpha", "user_profiles":[{"key":"alpha"},{"key":"beta"}],
            "companion_enabled":true, "companion_instance_id":Uuid::new_v4().to_string(),
            "companion_paired_devices":[device(DEVICE)], "companion_device_name":"桌宠测试",
            "llm_api_url":"https://example.invalid/v1","llm_api_key":"fixture-only",
            "llm_model_id":"mock","llm_web_search_enabled":true,
        }),
        Value::Null,
    );
    let ctx = host.ctx.clone();
    let endpoint = Endpoint::load(&ctx, &ctx.cfg()).await.unwrap();
    let hub = Hub::new(ctx.clone(), endpoint);
    let login = auth::Login::Credentials {
        id: DEVICE.to_owned(),
        digest: auth::hash(CREDENTIAL),
    };
    let (client, ()) = tokio::join!(login.authenticate(&ctx), async {
        let Event::Patch {
            permit,
            expected,
            changes,
            reply,
        } = host.event().await
        else {
            panic!("missing authentication")
        };
        reply
            .send(permit.valid() && host.patch(&expected, &changes))
            .unwrap();
    });
    (host, hub.listen(client.unwrap()).unwrap())
}

#[tokio::test]
async fn toggles_revoke_queued_device_calls_even_when_settings_reads_coalesce() {
    for field in [
        "active_user_profile",
        "companion_enabled",
        "companion_paired_devices",
    ] {
        let (mut host, session) = session().await;
        let payload = json!({"v":1,"id":"req","method":"history.list"});
        let (result, ()) = tokio::join!(session.request(&payload), async {
            let Event::Chat { permit, reply, .. } = host.event().await else {
                panic!("missing queued operation");
            };
            assert!(permit.valid());
            let old = host.ctx.cfg();
            let mut changed = (*old).clone();
            changed[field] = match field {
                "active_user_profile" => json!("beta"),
                "companion_enabled" => json!(false),
                _ => json!([]),
            };
            host.ctx.routes.reload(&host.settings, changed);
            host.ctx.routes.reload(&host.settings, (*old).clone());
            assert!(!permit.valid());
            let _ = reply.send(Ok(json!({"private":true})));
        });
        assert_eq!(result, Err("PROFILE_UNAVAILABLE"));
        assert_eq!(session.available(), field == "active_user_profile");
    }
}

#[tokio::test]
async fn private_requests_cannot_override_origin_or_outlive_an_authorization() {
    let (mut host, session) = session().await;
    let payload = json!({"v":1,"id":"req","method":"chat.send","params":{
        "text":"  hello  ","_profile":"other","mcp":true,"attachments":["ignored"],
        "_stream":"forged","_ifRevision":[1],"origin":"plugin"
    }});
    let (result, ()) = tokio::join!(session.request(&payload), async {
        let Event::Chat {
            source,
            method,
            params,
            reply,
            permit,
        } = host.event().await
        else {
            panic!("missing private RPC")
        };
        assert!(permit.valid());
        assert_eq!(source, format!("android:{DEVICE}"));
        assert_eq!(method, "chat.send");
        assert_eq!(params, json!({"text":"hello","_profile":"alpha"}));
        reply.send(Ok(json!({"accepted":true}))).unwrap();
    });
    assert_eq!(result, Ok(json!({"accepted":true})));

    let payload = json!({"v":1,"id":"req","method":"state.get"});
    let (result, ()) = tokio::join!(session.request(&payload), async {
        let Event::Chat { method, reply, .. } = host.event().await else {
            panic!("missing state lookup")
        };
        assert_eq!(method, "state.get");
        host.settings
            .send_modify(|cfg| Arc::make_mut(cfg)["active_user_profile"] = json!("beta"));
        let _ = reply.send(Ok(json!({"private":true})));
    });
    assert_eq!(result, Err("PROFILE_UNAVAILABLE"));
    let hello = session.hello().await.unwrap();
    assert_eq!(hello["profileAvailable"], false);
    assert_eq!(hello["state"]["messages"], json!([]));
    assert_eq!(hello["desktopInstanceId"], session.hub.endpoint.id);
    assert_eq!(hello["capabilities"]["mcp"], false);
    assert_eq!(hello["capabilities"]["computerUse"], false);
    assert_eq!(hello["capabilities"]["webSearch"], false);
    assert!(!hello.to_string().contains("fixture-only"));

    host.settings
        .send_modify(|cfg| Arc::make_mut(cfg)["active_user_profile"] = json!("alpha"));
    let unknown = json!({"v":1,"id":"req","method":"chat.interrupt"});
    assert_eq!(session.request(&unknown).await, Err("METHOD_NOT_FOUND"));
    let oversized =
        json!({"v":1,"id":"req","method":"chat.send","params":{"text":"字".repeat(6000)}});
    assert_eq!(session.request(&oversized).await, Err("INVALID_TEXT"));
    assert!(host.events.try_recv().is_err());
}

async fn publication(session: &mut Session, expected: &str) -> Arc<Value> {
    let item = timeout(TIMEOUT, session.events.recv())
        .await
        .unwrap()
        .unwrap();
    let Push::Update(name, data, permit) = item else {
        panic!("unexpected PCM")
    };
    assert!(permit.valid());
    assert_eq!(name, expected);
    data
}

#[tokio::test]
async fn rapid_profile_switch_revokes_queued_state_and_requests_a_fresh_snapshot() {
    let (mut host, mut session) = session().await;
    let hub = session.hub.clone();
    let poll = tokio::spawn(async move { hub.poll().await });
    session.ready(true);
    let Event::Chat { reply, .. } = host.event().await else {
        panic!("missing state");
    };
    let state = json!({"mode":"private","conversationId":"7","messages":[{"content":"synthetic"}],
        "_revision":["instance",1],"streamingText":""});
    reply.send(Ok(state.clone())).unwrap();
    let first = timeout(TIMEOUT, session.events.recv())
        .await
        .unwrap()
        .unwrap();
    let Push::Update("state.changed", _, permit) = first else {
        panic!("missing queued snapshot");
    };
    assert!(permit.valid());
    let old = host.ctx.cfg();
    let mut temporary = (*old).clone();
    temporary["active_user_profile"] = json!("beta");
    host.ctx.routes.reload(&host.settings, temporary);
    host.ctx.routes.reload(&host.settings, (*old).clone());
    assert!(!permit.valid());
    let Event::Chat { params, reply, .. } = host.event().await else {
        panic!("missing new poll");
    };
    assert_eq!(params, json!({"_profile":"alpha"}));
    reply.send(Ok(state.clone())).unwrap();
    let refreshed = publication(&mut session, "state.changed").await;
    assert_eq!(refreshed["messages"], state["messages"]);
    poll.abort();
    assert!(poll.await.unwrap_err().is_cancelled());
}

#[tokio::test]
async fn polling_is_serial_private_conditional_and_stops_with_last_subscriber() {
    let (mut host, mut session) = session().await;
    let hub = session.hub.clone();
    let poll = tokio::spawn(async move { hub.poll().await });
    let delay = Duration::from_millis(280);
    assert!(timeout(delay, host.events.recv()).await.is_err());

    session.ready(true);
    let Event::Chat {
        source,
        method,
        params,
        reply,
        permit,
    } = host.event().await
    else {
        panic!("missing state RPC")
    };
    assert!(permit.valid());
    assert_eq!(source, "android:state");
    assert_eq!(method, "state.get");
    assert_eq!(params, json!({"_profile":"alpha"}));
    assert!(timeout(delay, host.events.recv()).await.is_err());
    let state = json!({"mode":"private","conversationId":"7","messages":[{"content":"private"}],
        "_revision":["instance",1],"isGenerating":true,"streamingText":"one"});
    reply.send(Ok(state.clone())).unwrap();
    let event = publication(&mut session, "state.changed").await;
    assert_eq!(event["messages"], state["messages"]);
    assert!(event.get("_revision").is_none());
    assert_eq!(
        publication(&mut session, "generation.delta").await["text"],
        "one"
    );

    let Event::Chat { params, reply, .. } = host.event().await else {
        panic!("missing conditional poll")
    };
    assert_eq!(params["_ifRevision"], state["_revision"]);
    reply.send(Ok(state)).unwrap();
    let Event::Chat { reply, .. } = host.event().await else {
        panic!("missing following poll")
    };
    assert!(session.events.try_recv().is_err());
    reply
        .send(Ok(json!({"_unchanged":true,"streamingText":"two"})))
        .unwrap();
    let delta = publication(&mut session, "generation.delta").await;
    assert_eq!(
        *delta,
        json!({"conversationId":"7","text":"two","isGenerating":true})
    );

    let Event::Chat { reply, .. } = host.event().await else {
        panic!("missing last poll")
    };
    session.ready(false);
    reply.send(Ok(json!({"streamingText":"late"}))).unwrap();
    assert!(timeout(delay, host.events.recv()).await.is_err());
    assert!(session.events.try_recv().is_err());
    session.ready(true);
    let Event::Chat { params, .. } = host.event().await else {
        panic!("missing resume poll")
    };
    assert!(params.get("_ifRevision").is_none());
    poll.abort();
    assert!(poll.await.unwrap_err().is_cancelled());
}

#[tokio::test]
async fn pairing_write_cannot_commit_after_temporary_token_withdrawal() {
    let cfg = json!({"companion_enabled":true,
        "companion_pairing_token_hash":auth::hash(TOKEN),
        "companion_pairing_expires_at":chrono::Utc::now().timestamp_millis()+60000,
        "companion_pairing_profile_key":"alpha","companion_paired_devices":[]});
    let mut host = Host::new(cfg.clone(), Value::Null);
    let ctx = host.ctx.clone();
    let parameters = bootstrap()["params"].clone();
    let (result, ()) = tokio::join!(auth::pair(&ctx, &parameters), async {
        let Event::Patch {
            expected,
            changes,
            permit,
            reply,
        } = host.event().await
        else {
            panic!("missing device write");
        };
        assert!(permit.valid());
        let mut revoked = cfg.clone();
        revoked["companion_pairing_token_hash"] = json!("");
        host.ctx.routes.reload(&host.settings, revoked);
        host.ctx.routes.reload(&host.settings, cfg.clone());
        assert!(!permit.valid());
        reply
            .send(permit.valid() && host.patch(&expected, &changes))
            .unwrap();
    });
    assert_eq!(result, Err("PAIRING_EXPIRED"));
    assert_eq!(*host.ctx.cfg(), cfg);
}

#[tokio::test]
async fn pairing_refuses_expired_tokens_invalid_device_and_credential_then_consumes_once() {
    let mut host = Host::new(
        json!({"companion_enabled":true,
        "companion_pairing_token_hash":auth::hash(TOKEN),
        "companion_pairing_expires_at":1,"companion_pairing_profile_key":"alpha",
        "companion_paired_devices":[]}),
        Value::Null,
    );
    let ctx = host.ctx.clone();
    let input = bootstrap()["params"].clone();
    assert_eq!(auth::pair(&ctx, &input).await, Err("PAIRING_EXPIRED"));
    host.settings.send_modify(|cfg| {
        Arc::make_mut(cfg)["companion_pairing_expires_at"] =
            json!(chrono::Utc::now().timestamp_millis() + 60_000)
    });
    let mut invalid = input.clone();
    invalid["deviceId"] = json!("invalid");
    assert_eq!(auth::pair(&ctx, &invalid).await, Err("INVALID_DEVICE_ID"));
    invalid = input.clone();
    invalid["credential"] = json!("short");
    assert_eq!(auth::pair(&ctx, &invalid).await, Err("WEAK_CREDENTIAL"));
    assert!(host.events.try_recv().is_err());
    let mut other = input.clone();
    other["deviceId"] = json!(SECOND);
    let (a, b, ()) = tokio::join!(auth::pair(&ctx, &input), auth::pair(&ctx, &other), async {
        let one = host.event().await;
        let two = host.event().await;
        for command in [one, two] {
            let Event::Patch {
                permit,
                expected,
                changes,
                reply,
            } = command
            else {
                panic!("missing atomic registration")
            };
            reply
                .send(permit.valid() && host.patch(&expected, &changes))
                .unwrap();
        }
    });
    assert_ne!(a.is_ok(), b.is_ok());
    assert!(a == Err("PAIRING_EXPIRED") || b == Err("PAIRING_EXPIRED"));
    assert_eq!(
        ctx.cfg()["companion_paired_devices"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(ctx.cfg()["companion_pairing_token_hash"], "");
    let cfg = ctx.cfg();
    let stored = &cfg["companion_paired_devices"][0];
    assert_eq!(stored["profile_key"], "alpha");
    assert_eq!(stored["name"], "测试");
    assert_eq!(stored["credential_hash"], auth::hash(CREDENTIAL));
    assert_eq!(stored["created_at"], stored["last_seen_at"]);
    assert!(stored["created_at"].as_i64().unwrap() > 0);
    assert_eq!(cfg["companion_pairing_expires_at"], 0);
    assert!(!cfg.to_string().contains(TOKEN));
    assert!(!cfg.to_string().contains(CREDENTIAL));
}
