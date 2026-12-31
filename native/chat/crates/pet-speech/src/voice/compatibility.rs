//! Service-level equivalents of the old Qt synthesis and stream tests.
//! No device, microphone, external model or personal settings are used.
use super::{
    realtime_tests::{event, http, probe_requests, wire},
    *,
};
use futures_util::{SinkExt, StreamExt};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    sync::oneshot,
    time::timeout,
};
use tokio_tungstenite::{accept_async, tungstenite::Message, WebSocketStream};

#[test]
fn translation_decision_is_shared_by_streaming_and_final_requests() {
    let enabled = json!({"tts_translate_to_selected_language":true});
    let disabled = json!({"tts_translate_to_selected_language":false});
    assert!(needs_translation(&enabled, "Japanese"));
    assert!(needs_translation(&json!({}), "English"));
    assert!(!needs_translation(&disabled, "Japanese"));
    for language in ["Chinese", "zh", "中文"] {
        assert!(!needs_translation(&enabled, language));
    }
}

#[test]
fn native_audio_preserves_deltas_and_resets_before_changing_layout() {
    let mut lip = String::new();
    let mono = (24000, 1);
    let mut resets = 0;
    for (text, expected) in [
        ("Hello", Some(("Hello", "English", false))),
        ("Hello world", Some((" world", "English", true))),
        ("Hello world", None),
    ] {
        assert_eq!(
            lip_delta(&mut lip, text, "English", Some(mono), mono, || resets += 1),
            expected
        );
    }
    assert_eq!(resets, 0);
    let delta = lip_delta(
        &mut lip,
        "Hello world!",
        "English",
        Some(mono),
        (48000, 2),
        || resets += 1,
    );
    assert_eq!(resets, 1);
    assert_eq!(delta, Some(("Hello world!", "English", false)));
}

#[test]
fn japanese_reference_text_uses_selected_collection_and_respects_the_opt_in() {
    let assets = Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(4)
        .unwrap();
    let root = assets.join("revue_starlight_audio_reference");
    let dialog: Value =
        serde_json::from_slice(&std::fs::read(root.join("dialog.json")).unwrap()).unwrap();
    let cfg = json!({"tts_reference_character":"rs_204","tts_use_reference_text":true});
    let name = field(&cfg, "tts_reference_character", "rui");
    for key in dialog.as_object().unwrap().keys() {
        let (request, _) = reference_request(assets, &cfg, key, "test", "Japanese", false);
        assert_eq!(request["prompt_text"], dialog[key]);
        assert!(!string(&request["prompt_text"]).is_empty());
    }
    for language in ["Japanese", "ja", "日文", "Chinese", "English"] {
        for enabled in [Value::Null, json!(false), json!(true)] {
            for stream in [false, true] {
                let cfg = json!({"tts_use_reference_text":enabled, "emotion_text":"ignored"});
                let (mut request, _) =
                    reference_request(assets, &cfg, name, "こんにちは", language, false);
                streaming::configure(&mut request, false, stream);
                assert_eq!(request["text"], "こんにちは");
                assert_eq!(request["refer_wav_path"], json!(root.join("rs_204.wav")));
                assert_eq!(
                    request["stream_mode"],
                    if stream { "normal" } else { "close" }
                );
                assert_eq!(request["media_type"], if stream { "ogg" } else { "wav" });
                assert!(request.get("emotion_text").is_none());
                if enabled == true && matches!(language, "Japanese" | "ja" | "日文") {
                    assert_eq!(request["prompt_text"], dialog[name]);
                } else {
                    assert!(request.get("prompt_text").is_none());
                }
            }
        }
    }
}

fn translation_config(listener: &TcpListener) -> Value {
    json!({"tts_api_url":format!("http://{}/voice",listener.local_addr().unwrap()),
        "tts_language":"Japanese","tts_preset":"irodori","tts_reference_character":"rs_204",
        "emotion_text":"優しく", "llm_aux_api_url":format!("http://{}/v1",listener.local_addr().unwrap()),
        "llm_aux_api_key":"synthetic-key","llm_aux_model_id":"translation-model",
        "llm_aux_enable_thinking":true})
}

#[tokio::test]
async fn translation_checks_headers_and_never_speaks_reasoning_or_gestures() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let cfg = translation_config(&listener);
    let server = tokio::spawn(async move {
        let (socket, _) = listener.accept().await.unwrap();
        let mut reader = BufReader::new(socket);
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        assert!(line.starts_with("POST /v1/chat/completions "));
        let mut headers = std::collections::HashMap::new();
        loop {
            line.clear();
            reader.read_line(&mut line).await.unwrap();
            if line.trim().is_empty() {
                break;
            }
            let (field, value) = line.trim().split_once(':').unwrap();
            headers.insert(field.to_ascii_lowercase(), value.trim().to_owned());
        }
        assert_eq!(headers["authorization"], "Bearer synthetic-key");
        assert_eq!(
            headers["user-agent"],
            concat!(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ",
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        );
        let mut bytes = vec![0; headers["content-length"].parse::<usize>().unwrap()];
        reader.read_exact(&mut bytes).await.unwrap();
        let payload: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(payload["messages"][1]["content"], "你好");
        assert_eq!(payload["model"], "translation-model");
        assert_eq!(payload["stream"], false);
        let body = json!({"choices":[{"message":{
            "content":"<thinking>private</thinking>[smile][mtn_wave]こんにちは",
            "reasoning_content":"never spoken"
        }}]})
        .to_string();
        let reply = format!("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",body.len());
        reader.get_mut().write_all(reply.as_bytes()).await.unwrap();
    });
    let text = timeout(Duration::from_secs(5), spoken_text(&cfg, "[action]你好"))
        .await
        .unwrap();
    server.await.unwrap();
    let text = text.unwrap();
    assert_eq!(text, "こんにちは");
    let assets = Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(4)
        .unwrap();
    let (mut request, _) = reference_request(assets, &cfg, "rs_204", &text, "Japanese", true);
    streaming::configure(&mut request, false, false);
    assert_eq!(request["emotion_text"], "優しく");
    assert_eq!(request["text"], "こんにちは");
    assert_eq!(request["stream_mode"], "close");
    assert_eq!(
        request["refer_wav_path"],
        json!(assets
            .join("revue_starlight_audio_reference")
            .join("rs_204.wav"))
    );
}

#[tokio::test]
async fn cancellation_closes_the_translation_socket_before_any_voice_request() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let cfg = translation_config(&listener);
    let mut job = crate::speak(
        Path::new(".").into(),
        cfg,
        "a".into(),
        "测试".into(),
        |_, _| {},
    )
    .unwrap();
    let (socket, _) = timeout(Duration::from_secs(3), listener.accept())
        .await
        .unwrap()
        .unwrap();
    let mut reader = BufReader::new(socket);
    let mut line = String::new();
    timeout(Duration::from_secs(3), reader.read_line(&mut line))
        .await
        .unwrap()
        .unwrap();
    assert!(line.starts_with("POST /v1/chat/completions "));
    job.cancel();
    assert!(timeout(Duration::from_secs(3), job.wait())
        .await
        .unwrap()
        .is_err());
    let mut tail = Vec::new();
    let closed = timeout(Duration::from_secs(3), reader.read_to_end(&mut tail))
        .await
        .unwrap();
    assert!(
        closed.is_ok() || closed.is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionReset)
    );
    assert!(timeout(Duration::from_millis(100), listener.accept())
        .await
        .is_err());
}

#[tokio::test]
async fn failed_irodori_translation_prevents_untranslated_synthesis() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let cfg = translation_config(&listener);
    let server = tokio::spawn(async move {
        http(
            &listener,
            "/v1/chat/completions",
            json!({"choices":[{"message":{"content":""}}]}),
        )
        .await;
        assert!(timeout(Duration::from_millis(250), listener.accept())
            .await
            .is_err());
    });
    let result = timeout(
        Duration::from_secs(4),
        synthesize_wav(Path::new("."), &cfg, "a", "你好"),
    )
    .await
    .unwrap();
    server.await.unwrap();
    assert!(result.unwrap_err().contains("Irodori"));
}

async fn websocket(listener: &TcpListener) -> WebSocketStream<tokio::net::TcpStream> {
    probe_requests(listener).await;
    let (socket, _) = listener.accept().await.unwrap();
    let mut ws = accept_async(socket).await.unwrap();
    ws.send(wire(json!({"type":"session.created","session":{"capabilities":{"continuous_text_to_audio":true}}}))).await.unwrap();
    let opts = event(ws.next().await.unwrap().unwrap());
    assert_eq!(
        opts["session"],
        json!({
            "model":"voice", "voice":"selected", "language_type":"Chinese", "mode":"server_commit",
            "continuous":true, "response_format":"pcm", "sample_rate":24000,
        })
    );
    ws
}

#[tokio::test]
async fn missing_continuous_capability_waits_for_a_clean_final_input() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let cfg = json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
    let (input, source) = realtime::input();
    input.append("Hello [smi");
    let server = tokio::spawn(async move {
        http(
            &listener,
            "/healthz",
            json!({"model":"voice","default_voice":"default"}),
        )
        .await;
        http(&listener, "/v1/voices", json!({"data":[]})).await;
        assert!(timeout(Duration::from_millis(100), listener.accept())
            .await
            .is_err());
        input.append("le]world!");
        input.finish("Hello [smile]world!");
        let payload = http(
            &listener,
            "/v1/audio/speech",
            json!({"output":{"audio":{"data":"AQIDBA=="}}}),
        )
        .await;
        assert_eq!(payload["text"], "Hello world!");
        assert_eq!(payload["voice"], "default");
        assert_eq!(payload["stream"], true);
    });
    let mut count = 0;
    let task = deliver(Path::new("."), &cfg, "a", source, |packet, text| {
        assert_eq!(packet.layout(), (24000, 1));
        assert_eq!(text, "Hello world!");
        count += 1;
        Ok(())
    });
    timeout(Duration::from_secs(6), task)
        .await
        .unwrap()
        .unwrap();
    server.await.unwrap();
    assert_eq!(count, 1);
}

#[tokio::test]
async fn websocket_rejection_before_audio_uses_one_http_request() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let cfg = json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
    let (input, source) = realtime::input();
    input.append("Hello ");
    let server = tokio::spawn(async move {
        let mut ws = websocket(&listener).await;
        ws.send(wire(
            json!({"type":"error","error":{"message":"update rejected"}}),
        ))
        .await
        .unwrap();
        assert!(timeout(Duration::from_millis(100), listener.accept())
            .await
            .is_err());
        input.append("world!");
        input.finish("Hello world!");
        let payload = http(
            &listener,
            "/v1/audio/speech",
            json!({"output":{"audio":{"data":"AQIDBA=="}}}),
        )
        .await;
        assert_eq!(payload["text"], "Hello world!");
        assert_eq!(payload["stream"], true);
    });
    let mut packets = vec![];
    let task = deliver(Path::new("."), &cfg, "a", source, |packet, text| {
        packets.push((packet.layout(), text.to_owned()));
        Ok(())
    });
    timeout(Duration::from_secs(6), task)
        .await
        .unwrap()
        .unwrap();
    server.await.unwrap();
    assert_eq!(packets, [((24000, 1), String::from("Hello world!"))]);
}

#[tokio::test]
async fn first_audio_precedes_finish_and_commits_transport_even_on_failure() {
    for error in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let cfg = json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
        let (input, source) = realtime::input();
        input.append("Hello [smi");
        let (tx, rx) = oneshot::channel();
        let server = tokio::spawn(async move {
            let mut ws = websocket(&listener).await;
            ws.send(wire(json!({"type":"session.updated","session":{
                "continuous":true,"response_format":"pcm","sample_rate":24000
            }})))
            .await
            .unwrap();
            let first = event(ws.next().await.unwrap().unwrap());
            assert_eq!(
                first,
                json!({"type":"input_text_buffer.append","text":"Hello "})
            );
            ws.send(wire(
                json!({"type":"response.audio.delta","delta":"AQIDBA=="}),
            ))
            .await
            .unwrap();
            rx.await.unwrap();
            input.append("le]world!");
            input.finish("Hello world!");
            let second = event(ws.next().await.unwrap().unwrap());
            assert_eq!(
                second,
                json!({"type":"input_text_buffer.append","text":"world!"})
            );
            assert_eq!(
                event(ws.next().await.unwrap().unwrap())["type"],
                "session.finish"
            );
            let end = if error {
                wire(json!({"type":"error","error":{"message":"failed"}}))
            } else {
                Message::Close(None)
            };
            ws.send(end).await.unwrap();
            assert!(timeout(Duration::from_millis(250), listener.accept())
                .await
                .is_err());
        });
        let mut tx = Some(tx);
        let mut count = 0;
        let task = deliver(Path::new("."), &cfg, "a", source, |packet, text| {
            assert_eq!(text, "Hello ");
            assert_eq!(packet.layout(), (24000, 1));
            count += 1;
            tx.take().unwrap().send(()).unwrap();
            Ok(())
        });
        assert!(timeout(Duration::from_secs(6), task)
            .await
            .unwrap()
            .is_err());
        server.await.unwrap();
        assert_eq!(count, 1);
    }
}
