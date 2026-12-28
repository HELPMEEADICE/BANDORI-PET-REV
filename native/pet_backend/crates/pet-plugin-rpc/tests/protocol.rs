use pet_plugin_rpc::*;
use serde_json::{json, Value};

fn fixtures() -> Vec<(Value, Vec<u8>)> {
    let cases: Vec<Value> = serde_json::from_str(include_str!("v1.json")).unwrap();
    cases
        .into_iter()
        .map(|mut case| {
            let hex = case["frame"].as_str().unwrap();
            let frame = (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect();
            (case["message"].take(), frame)
        })
        .collect()
}

#[test]
fn python_golden_and_arbitrary_fragmentation() {
    let (messages, frames): (Vec<_>, Vec<_>) = fixtures().into_iter().unzip();
    let mut encoder = FrameEncoder::default();
    for (msg, frame) in messages.iter().zip(&frames) {
        assert_eq!(encoder.encode(msg).unwrap(), frame);
    }
    let stream = frames.concat();
    for chunk in [1, 2, 3, 4, 5, 7, 50, 128, stream.len()] {
        let mut decoder = FrameDecoder::default();
        let mut result = vec![];
        for part in stream.chunks(chunk) {
            result.extend(decoder.feed(part).unwrap());
        }
        decoder.finish().unwrap();
        assert_eq!(result, messages);
    }
}

#[test]
fn constructors_preserve_envelopes() {
    let cases = fixtures();
    let request = &cases[1].0;
    assert_eq!(
        request_message("💖", "callback.invoke", request["params"].clone()),
        *request
    );
    assert_eq!(event_message("plugin.ready", json!({})), cases[2].0);
    assert_eq!(
        response_message("auth:1", json!({"ok":true}), None),
        cases[3].0
    );
    assert_eq!(
        response_message("💖", Value::Null, Some(cases[4].0["error"].clone())),
        cases[4].0
    );
}

#[test]
fn malformed_input_closes_stream() {
    for payload in [
        &b"\xff"[..],
        b"{",
        b"[]",
        b"null",
        br#"{"v":1,"kind":"event","method":"x","params":NaN}"#,
        br#"{"v":1,"kind":"event","method":"x","params":Infinity}"#,
        br#"{"v":1,"kind":"event","method":"x","params":-Infinity}"#,
        br#"{"v":1,"kind":"event","method":"x","params":1e999}"#,
    ] {
        let mut decoder = FrameDecoder::default();
        decoder.feed(&(payload.len() as u32).to_be_bytes()).unwrap();
        assert!(decoder.feed(payload).is_err());
        assert!(matches!(decoder.feed(&[]), Err(Error::Disconnected)));
    }
    for bad in [
        json!({"v":2,"kind":"event","method":"x"}),
        json!({"v":1,"kind":"event","method":false}),
        json!({"v":1,"kind":"event","method":"a".repeat(257)}),
        json!({"v":1,"kind":"request","method":"x","id":""}),
        json!({"v":1,"kind":"response","id":"💖".repeat(129)}),
        json!({"v":1,"kind":"response","id":"x","error":null}),
        json!({"v":1,"kind":"unknown"}),
    ] {
        assert!(FrameDecoder::default()
            .feed(&encode_message(&bad).unwrap())
            .is_err());
    }
    let valid = request_message(&"💖".repeat(128), &"💖".repeat(256), Value::Null);
    assert_eq!(
        FrameDecoder::default()
            .feed(&encode_message(&valid).unwrap())
            .unwrap(),
        [valid]
    );
}

#[test]
fn size_limit_and_truncation() {
    for n in [0_u32, MAX_MESSAGE_BYTES as u32 + 1, u32::MAX] {
        assert!(matches!(
            FrameDecoder::default().feed(&n.to_be_bytes()),
            Err(Error::Size)
        ));
    }
    let mut msg = event_message("test", json!(""));
    let count = MAX_MESSAGE_BYTES + 4 - encode_message(&msg).unwrap().len();
    msg["params"] = Value::String("a".repeat(count));
    let frame = encode_message(&msg).unwrap();
    assert_eq!(frame.len(), MAX_MESSAGE_BYTES + 4);
    assert!(FrameDecoder::new(MAX_MESSAGE_BYTES - 1)
        .feed(&frame)
        .is_err());
    assert_eq!(FrameDecoder::default().feed(&frame).unwrap(), [msg.clone()]);
    for n in [1, 3, 4, frame.len() - 1] {
        let mut decoder = FrameDecoder::default();
        assert!(decoder.feed(&frame[..n]).unwrap().is_empty());
        assert!(matches!(decoder.finish(), Err(Error::Truncated)));
    }
    msg["params"] = Value::String("a".repeat(count + 1));
    assert!(matches!(encode_message(&msg), Err(Error::Oversized)));
}

#[test]
fn nested_pending_response_ownership() {
    let mut calls = PendingRequests::default();
    calls.begin("outer", 10000).unwrap();
    calls.begin("nested", 10000).unwrap();
    assert!(matches!(calls.begin("outer", 1), Err(Error::Duplicate)));
    assert!(!calls.complete("unknown").unwrap());
    assert!(calls.complete("nested").unwrap());
    assert!(!calls.complete("nested").unwrap());
    assert!(calls.complete("outer").unwrap());
    calls.begin("cancelled", 10000).unwrap();
    assert!(calls.cancel("cancelled"));
    assert!(!calls.complete("cancelled").unwrap());
    assert!(matches!(
        calls.begin("timeout", 0),
        Err(Error::InvalidTimeout)
    ));
    calls.begin("timeout", 1).unwrap();
    std::thread::sleep(std::time::Duration::from_millis(5));
    assert!(matches!(calls.complete("timeout"), Err(Error::Timeout)));
    calls.begin("left", 10000).unwrap();
    assert_eq!(calls.disconnect(), ["left"]);
    assert!(matches!(calls.begin("other", 1), Err(Error::Disconnected)));
}

#[test]
fn preserve_python_double_precision() {
    let msg = event_message("float", json!([0.9452706955539223, 1e-300, 1e300]));
    let mut decoder = FrameDecoder::default();
    let decoded = decoder.feed(&encode_message(&msg).unwrap()).unwrap();
    assert_eq!(decoded, [msg]);
}
