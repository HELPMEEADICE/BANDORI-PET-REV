use super::*;

#[test]
fn frames_preserve_unicode_and_message_boundaries() {
    let messages = [
        json!({"v":1, "kind":"event", "method":"log.write", "params":{"message":"你好"}}),
        json!({"v":1, "kind":"response", "id":"2", "result":null}),
    ];
    let mut frames = vec![];
    for message in &messages {
        write_frame(&mut frames, message).unwrap();
    }
    assert_eq!(
        &frames[..4],
        &(messages[0].to_string().len() as u32).to_be_bytes()
    );
    let mut input = frames.as_slice();
    for message in messages {
        assert_eq!(decode(&read_frame(&mut input).unwrap()).unwrap(), message);
    }
    assert!(input.is_empty());
}

#[test]
fn rejects_oversized_and_malformed_frames() {
    assert!(read_frame(&mut &[0, 0, 0, 0][..]).is_err());
    assert!(read_frame(&mut &[0, 0x20, 0, 1][..]).is_err());
    assert!(read_frame(&mut &[0, 0, 0, 4, 1][..]).is_err());
    assert!(write_frame(&mut vec![], &json!("a".repeat(MAX_MESSAGE))).is_err());
    for invalid in [
        json!({"v":2,"kind":"event","method":"callback.notify"}),
        json!({"v":1,"kind":"request","method":"callback.invoke"}),
        json!({"v":1,"kind":"event","method":""}),
        json!({"v":1,"kind":"response","id":"2","error":"invalid"}),
        json!({"v":1,"kind":"unknown"}),
    ] {
        assert!(decode(&serde_json::to_vec(&invalid).unwrap()).is_err());
    }
}
