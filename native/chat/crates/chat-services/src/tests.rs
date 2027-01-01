//! Offline contract tests. No process is launched and no real settings,
//! history or API credentials are used.
use crate::{ChatService, Conversation, Message, ReplyEvent};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::mpsc::{self, Receiver},
    thread,
    time::Duration,
};
use tempfile::{tempdir, TempDir};
mod screen;
mod tools;

fn setup(settings: Value) -> (TempDir, ChatService) {
    let tmp = tempdir().unwrap();
    let base = tmp.path();
    fs::write(base.join("config.json"), settings.to_string()).unwrap();
    fs::write(
        base.join("outfit.json"),
        json!({"characters":{"a":{"display":"角色甲"},"b":{"display":"角色乙"}}}).to_string(),
    )
    .unwrap();
    let svc = ChatService::open(&base.join("config.json"), &base.join("data.db"), base).unwrap();
    (tmp, svc)
}
fn private(svc: &ChatService) -> Conversation {
    svc.new_conversation(&["a".into()]).unwrap()
}
fn group(svc: &ChatService) -> Conversation {
    svc.new_conversation(&["b".into(), "a".into()]).unwrap()
}
fn user(svc: &ChatService, conv: &Conversation, text: &str) -> Message {
    svc.insert(
        conv,
        Message {
            content: text.into(),
            role: "user".into(),
            ..Default::default()
        },
    )
    .unwrap()
}

#[test]
fn chronological_pages_edit_delete_and_cross_profile_rejection() {
    let (tmp, svc) =
        setup(json!({"user_profiles":[{"key":"one"},{"key":"two"}],"active_user_profile":"two"}));
    let conv = private(&svc);
    assert_eq!(conv.user_key, "two");
    let first = user(&svc, &conv, "初次发言");
    let second = svc.save_external_reply(&conv, "回复").unwrap();
    let last = user(&svc, &conv, "末条");
    assert_eq!(svc.conversations(&conv.members).unwrap()[0].id, conv.id);
    assert_eq!(
        svc.history(&conv, None, 2)
            .unwrap()
            .iter()
            .map(|m| m.id)
            .collect::<Vec<_>>(),
        [second.id, last.id]
    );
    assert_eq!(
        svc.history(&conv, Some(second.id), 2).unwrap()[0].id,
        first.id
    );
    svc.edit_message(&conv, first.id, "修订").unwrap();
    assert_eq!(svc.message(&conv, first.id).unwrap().content, "修订");
    svc.delete_message(&conv, second.id).unwrap();
    assert_eq!(svc.history(&conv, None, 0).unwrap().len(), 2);
    let config = tmp.path().join("other.json");
    fs::write(&config, r#"{"user_name":"different"}"#).unwrap();
    let other = ChatService::open(&config, &tmp.path().join("data.db"), tmp.path()).unwrap();
    let mut forged = conv.clone();
    forged.user_key = other.user_key().to_owned();
    assert!(other.history(&forged, None, 10).is_err());
    assert!(other.delete_conversation(&forged).is_err());
    svc.delete_conversation(&conv).unwrap();
    assert!(svc.conversations(&conv.members).unwrap().is_empty());
}

#[test]
fn group_identity_labels_and_background_match_legacy_storage() {
    let (_tmp, svc) = setup(json!({}));
    let g = group(&svc);
    assert_eq!(g.key(), "__group__:a|b");
    svc.rename_group(&g, "我的群聊").unwrap();
    assert_eq!(svc.group_name(&g).unwrap(), "我的群聊");
    svc.set_background(&g, "音乐会").unwrap();
    assert_eq!(svc.background(&g).unwrap(), "音乐会");
    let msg = svc
        .insert(
            &g,
            Message {
                role: "assistant".into(),
                character: "a".into(),
                content: "你好".into(),
                ..Default::default()
            },
        )
        .unwrap();
    let actual = svc.message(&g, msg.id).unwrap();
    assert_eq!(actual.character, "a");
    assert_eq!(actual.content, "你好");
    assert_eq!(svc.stored_content(&g, &actual), "【角色甲】\n你好");
    assert_eq!(
        svc.conversations(&["a".into(), "b".into()]).unwrap()[0].id,
        g.id
    );
    assert_eq!(svc.group_chats().unwrap()[0].id, g.id);
    svc.delete_conversation(&g).unwrap();
    assert!(svc.group_chats().unwrap().is_empty());
    assert_eq!(svc.background(&g).unwrap(), "");
}

#[test]
fn private_sidebar_and_group_removal_do_not_cross_profiles() {
    let (tmp, svc) = setup(json!({"user_name":"first"}));
    let config = tmp.path().join("second.json");
    fs::write(&config, r#"{"user_name":"second"}"#).unwrap();
    let other = ChatService::open(&config, &tmp.path().join("data.db"), tmp.path()).unwrap();
    let a = private(&svc);
    user(&svc, &a, "较早");
    let b = svc.new_conversation(&["b".into()]).unwrap();
    user(&svc, &b, "本次内容");
    user(&other, &private(&other), "其他用户");
    let sidebar = svc.private_conversations().unwrap();
    assert_eq!(sidebar.len(), 2);
    assert_eq!(sidebar[0].title, "本次内容");
    assert_eq!(sidebar[0].members, vec!["b"]);
    assert!(sidebar[0].updated_at >= sidebar[1].updated_at);
    assert_eq!(svc.latest_private("b").unwrap().unwrap(), sidebar[0]);
    let g = group(&svc);
    let g2 = group(&svc);
    let g3 = group(&other);
    user(&svc, &g, "第一段");
    user(&svc, &g2, "第二段");
    user(&other, &g3, "另一档案");
    svc.set_background(&g, "背景一").unwrap();
    svc.set_background(&g2, "背景二").unwrap();
    other.set_background(&g3, "另一档案背景").unwrap();
    assert_eq!(svc.group_chats().unwrap()[0].id, g2.id);
    assert_eq!(svc.conversations(&g.members).unwrap().len(), 2);
    svc.delete_conversation(&g2).unwrap();
    assert_eq!(svc.group_chats().unwrap()[0].id, g.id);
    assert_eq!(svc.background(&g2).unwrap(), "");
    assert_eq!(svc.background(&g).unwrap(), "背景一");
    svc.set_background(&g2, "仅有背景也应删除").unwrap();
    assert!(svc.delete_group(&g3).is_err());
    svc.delete_group(&g).unwrap();
    assert!(svc.group_chats().unwrap().is_empty());
    assert!(svc.conversations(&g.members).unwrap().is_empty());
    assert_eq!(other.history(&g3, None, 20).unwrap()[0].content, "另一档案");
    assert_eq!(other.background(&g3).unwrap(), "另一档案背景");
}

#[test]
fn screen_reply_compares_tail_in_a_single_transaction() {
    let (_tmp, svc) = setup(json!({}));
    let conv = private(&svc);
    assert!(svc.save_screen_reply(&conv, "初始", None, true).unwrap());
    assert!(!svc.save_screen_reply(&conv, "重复", None, true).unwrap());
    let before = svc.history(&conv, None, 1).unwrap()[0].id;
    let current = user(&svc, &conv, "新问题");
    assert!(!svc
        .save_screen_reply(&conv, "过期", Some(before), false)
        .unwrap());
    assert!(svc
        .save_screen_reply(&conv, "新回复", Some(current.id), false)
        .unwrap());
    assert_eq!(svc.history(&conv, None, 0).unwrap().len(), 3);
}

#[test]
fn managed_copies_only_and_images_in_current_prompt_only() {
    let (tmp, svc) = setup(json!({}));
    let conv = private(&svc);
    let source = tmp.path().join("one.png");
    fs::write(&source, b"abc").unwrap();
    let copy = svc.import_attachment(&source).unwrap();
    assert_ne!(copy["path"], source.to_string_lossy().as_ref());
    let outside = json!({"type":"image","path":source});
    assert!(svc.safe_attachment(&outside).is_none());
    let msg = svc
        .insert(
            &conv,
            Message {
                attachments: vec![copy],
                role: "user".into(),
                content: "图像".into(),
                ..Default::default()
            },
        )
        .unwrap();
    let old = svc
        .messages(&json!({}), &conv, "a", false, msg.id + 1, None)
        .unwrap();
    assert_eq!(old[1]["content"], "图像");
    let current = svc
        .messages(&json!({}), &conv, "a", false, msg.id, None)
        .unwrap();
    assert_eq!(
        current[1]["content"][1]["image_url"]["url"],
        "data:image/png;base64,YWJj"
    );
}

#[test]
fn settings_patch_preserves_other_fields_and_rejects_unrelated_keys() {
    let (tmp, svc) = setup(json!({"future":123,"user_name":"legacy"}));
    assert_eq!(svc.user_key(), "legacy");
    svc.update_preferences(&json!({"chat_window_width":860}))
        .unwrap();
    assert_eq!(svc.settings().unwrap()["future"], 123);
    assert!(svc
        .update_preferences(&json!({"llm_api_url":"http://example.invalid"}))
        .is_err());
    fs::write(tmp.path().join("config.json"), "{").unwrap();
    assert!(svc
        .update_preferences(&json!({"chat_window_width":700}))
        .is_err());
    assert_eq!(
        fs::read_to_string(tmp.path().join("config.json")).unwrap(),
        "{"
    );
}

#[test]
fn exit_preferences_retry_contention_without_overwriting_concurrent_updates() {
    use pet_config::AppConfigTransaction;
    use std::time::Instant;

    let (tmp, svc) = setup(json!({"future":123,"user_name":"legacy"}));
    let path = tmp.path().join("config.json");
    let owner = AppConfigTransaction::begin(&path).unwrap();
    // A busy lock must not consume the normal ten-second acquisition timeout.
    assert!(svc
        .update_exit_preferences_until(
            &json!({"chat_window_width":700}),
            Instant::now() + Duration::from_millis(100),
        )
        .is_err());
    assert!(svc.settings().unwrap().get("chat_window_width").is_none());

    thread::scope(|scope| {
        scope.spawn(move || {
            thread::sleep(Duration::from_millis(150));
            owner
                .commit(br#"{"future":456,"user_name":"legacy"}"#)
                .unwrap();
        });
        svc.update_exit_preferences(&json!({"chat_window_width":860}))
            .unwrap();
    });
    let cfg = svc.settings().unwrap();
    assert_eq!(cfg["future"], 456);
    assert_eq!(cfg["chat_window_width"], 860);
    assert!(svc
        .update_exit_preferences(&json!({"llm_api_url":"http://example.invalid"}))
        .is_err());
    assert!(svc.settings().unwrap().get("llm_api_url").is_none());
}

fn read_request(socket: &mut TcpStream) -> (String, Value) {
    socket
        .set_read_timeout(Some(Duration::from_secs(5)))
        .unwrap();
    let mut r = BufReader::new(socket);
    let mut first = String::new();
    r.read_line(&mut first).unwrap();
    let mut len = 0;
    loop {
        let mut line = String::new();
        r.read_line(&mut line).unwrap();
        if line.trim().is_empty() {
            break;
        }
        if let Some(n) = line.to_lowercase().strip_prefix("content-length:") {
            len = n.trim().parse::<usize>().unwrap()
        }
    }
    let mut data = vec![0; len];
    r.read_exact(&mut data).unwrap();
    (first, serde_json::from_slice(&data).unwrap())
}

fn server(responses: Vec<String>) -> (String, Receiver<(String, Value)>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/v1", listener.local_addr().unwrap());
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        for body in responses {
            let (mut socket, _) = listener.accept().unwrap();
            let request = read_request(&mut socket);
            let _ = tx.send(request);
            write!(socket,"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",body.len()).unwrap();
            // Deliberately split multibyte characters and SSE lines.
            for piece in body.as_bytes().chunks(7) {
                if socket.write_all(piece).is_err() {
                    break;
                }
            }
        }
    });
    (url, rx)
}

fn events(rx: crate::ReplyEvents) -> Vec<ReplyEvent> {
    let mut out = Vec::new();
    loop {
        let msg = rx.recv_timeout(Duration::from_secs(5)).unwrap();
        let done = matches!(
            msg,
            ReplyEvent::Done | ReplyEvent::Cancelled | ReplyEvent::Error(_)
        );
        out.push(msg);
        if done {
            return out;
        }
    }
}

fn delta(content: &str) -> String {
    format!(
        "data: {}\r\n\r\n",
        json!({"choices":[{"delta":{"content":content}}]})
    )
}
fn reply(content: &str) -> String {
    delta(content) + "data: [DONE]\n\n"
}

#[test]
fn chat_stream_splits_thoughts_actions_and_persists_usage() {
    let body=delta("<thi")+&delta("nk>推理</think>你好[sm")+&delta("ile]")+
        "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":9,\"completion_tokens\":4}}\n\ndata: [DONE]\n\n";
    let (url, requests) = server(vec![body, reply("第二次")]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_custom_system_prompt":"始终简洁"}),
    );
    let conv = private(&svc);
    let list = events(svc.send(&conv, "测试".into(), vec![]).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    let (path, body) = requests.recv().unwrap();
    assert!(path.starts_with("POST /v1/chat/completions "));
    assert!(body["messages"][0]["content"]
        .as_str()
        .unwrap()
        .contains("始终简洁"));
    let saved = svc.history(&conv, None, 20).unwrap();
    assert_eq!(saved[1].content, "你好");
    assert_eq!(saved[1].reasoning, "推理");
    assert_eq!(saved[1].tool_trace["actions"][0], "smile");
    assert_eq!(svc.token_usage(&conv).unwrap()["total_tokens"], 13);
    let list = events(svc.edit_and_retry(&conv, saved[0].id, "改写".into()).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    let history = svc.history(&conv, None, 50).unwrap();
    assert_eq!(history.len(), 2);
    assert_eq!(history[0].content, "改写");
    assert_eq!(history[1].content, "第二次");
}

#[test]
fn stateless_responses_replays_call_and_matching_output_without_duplicate_tools() {
    let call = json!({"type":"response.completed","response":{"output":[{"type":"function_call","call_id":"poke-id","name":"poke_user","arguments":""}]}});
    let done = json!({"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"done"}]}]}});
    let (url, requests) = server(vec![
        format!("data: {call}\n\n"),
        format!("data: {done}\n\n"),
    ]);
    let (_tmp, svc) =
        setup(json!({"llm_api_url":url,"llm_api_mode":"responses","llm_model_id":"mock"}));
    let conv = private(&svc);
    let list = events(svc.send(&conv, "please poke".into(), vec![]).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    assert_eq!(
        list.iter()
            .filter(|e| matches!(e, ReplyEvent::Poke { .. }))
            .count(),
        1
    );
    requests.recv().unwrap();
    let second = requests.recv().unwrap().1;
    assert!(second.get("previous_response_id").is_none());
    assert_eq!(
        second["input"][1],
        json!({"type":"function_call","call_id":"poke-id","name":"poke_user","arguments":"{}"})
    );
    assert_eq!(second["input"][2]["type"], "function_call_output");
    assert_eq!(second["input"][2]["call_id"], "poke-id");
    assert_eq!(svc.history(&conv, None, 1).unwrap()[0].content, "done");
}

#[test]
fn auxiliary_vision_only_sees_attached_images_and_the_question() {
    let (url, requests) = server(vec![
        json!({"choices":[{"message":{"content":"<think>private-analysis</think>observation"}}]})
            .to_string(),
        reply("visible"),
    ]);
    let (tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"main","llm_aux_model_id":"eyes",
        "llm_aux_vision_fallback_enabled":true}),
    );
    let conv = private(&svc);
    user(&svc, &conv, "history-hidden-from-aux");
    let image = tmp.path().join("test.png");
    fs::write(&image, b"fixture").unwrap();
    let text = tmp.path().join("test.txt");
    fs::write(&text, b"text-hidden-from-aux").unwrap();
    let list = events(
        svc.send(
            &conv,
            "question".into(),
            vec![
                svc.import_attachment(&image).unwrap(),
                svc.import_attachment(&text).unwrap(),
            ],
        )
        .1,
    );
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    let aux = requests.recv().unwrap().1;
    assert_eq!(aux["model"], "eyes");
    assert!(aux.get("tools").is_none());
    let body = aux.to_string();
    assert!(body.contains("data:image/png;base64,") && body.contains("question"));
    assert!(!body.contains("hidden-from-aux"));
    let main = requests.recv().unwrap().1.to_string();
    assert!(main.contains("observation") && main.contains("text-hidden-from-aux"));
    assert!(!main.contains("data:image/") && !main.contains("private-analysis"));
}

#[test]
fn speech_direction_is_terminal_and_does_not_authorize_arbitrary_tools() {
    let direction = |name: &str| {
        json!({"choices":[{"message":{"tool_calls":[{"id":"speech",
        "function":{"name":name,"arguments":json!({"emotion_text":"元気に話す"}).to_string()}}]}}],
        "usage":{"input_tokens":9,"output_tokens":2}})
        .to_string()
    };
    let (url, requests) = server(vec![
        reply("one[smile]"),
        direction("emotion_text"),
        reply("two"),
        direction("poke_user"),
    ]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","tts_enabled":true,"tts_preset":"irodori"}),
    );
    let conv = private(&svc);
    for expected in ["元気に話す", pet_agent::emotion::DEFAULT] {
        let list = events(svc.send(&conv, "chat".into(), vec![]).1);
        assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
        assert!(!list.iter().any(|e| matches!(e, ReplyEvent::Poke { .. })));
        requests.recv().unwrap();
        let body = requests.recv().unwrap().1;
        assert_eq!(body["tool_choice"]["function"]["name"], "emotion_text");
        assert_eq!(body["tools"].as_array().unwrap().len(), 1);
        let msg = &svc.history(&conv, None, 1).unwrap()[0];
        assert_eq!(msg.speech_emotion(), expected);
        assert_eq!(msg.tool_trace["llm_usage"]["estimated"], true);
        assert!(
            msg.tool_trace["llm_usage"]["total_tokens"]
                .as_u64()
                .unwrap()
                > 11
        );
        if expected != pet_agent::emotion::DEFAULT {
            assert_eq!(body["messages"][1]["content"], "one[smile]");
        }
    }
}

#[test]
fn responses_and_remote_omit_all_desktop_tools() {
    let (url,requests)=server(vec!["data: {\"type\":\"response.output_text.delta\",\"delta\":\"远程\"}\n\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"abc\"}}\n\n".into()]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_api_mode":"responses",
        "llm_web_search_enabled":true,"llm_mcp_enabled":true,"llm_mcp_servers":[{"url":"invalid","transport":"http","require_approval":"never"}]}),
    );
    let conv = private(&svc);
    let list = events(svc.send_remote(&conv, "@command".into()).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    let (path, body) = requests.recv().unwrap();
    assert!(path.starts_with("POST /v1/responses "));
    assert_eq!(body["input"][0]["content"], "@command");
    assert!(body.get("tools").is_none());
    assert_eq!(svc.history(&conv, None, 1).unwrap()[0].content, "远程");
}

#[test]
fn incomplete_tool_stream_and_corrupt_sse_fail_without_saving_reply() {
    let (url,_)=server(vec![
        "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"name\":\"x\",\"arguments\":\"{}\"}}]}}]}\n".into(),
        "data: {\"broken\":\n".into()]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = private(&svc);
    for expected in ["不完整", "JSON"] {
        let list = events(svc.send(&conv, "消息".into(), vec![]).1);
        assert!(
            matches!(list.last(),Some(ReplyEvent::Error(e)) if e.contains(expected)),
            "{list:?}"
        );
    }
    assert!(svc
        .history(&conv, None, 20)
        .unwrap()
        .iter()
        .all(|m| m.role == "user"));
}

#[test]
fn cancel_drops_stalled_http_and_never_saves_partial_output() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let worker = thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        read_request(&mut socket);
        write!(
            socket,
            "HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n{}",
            delta("一半")
        )
        .unwrap();
        let mut byte = [0];
        let n = socket.read(&mut byte);
        assert!(
            matches!(n, Ok(0))
                || matches!(n,Err(ref e) if e.kind()==std::io::ErrorKind::ConnectionReset)
        );
    });
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = private(&svc);
    let (token, rx) = svc.send(&conv, "消息".into(), vec![]);
    loop {
        match rx.recv_timeout(Duration::from_secs(4)).unwrap() {
            ReplyEvent::Delta { .. } => break,
            ReplyEvent::Error(e) => panic!("{e}"),
            _ => {}
        }
    }
    token.cancel();
    assert!(matches!(
        rx.recv_timeout(Duration::from_secs(1)),
        Ok(ReplyEvent::Cancelled)
    ));
    worker.join().unwrap();
    assert_eq!(svc.history(&conv, None, 2).unwrap().len(), 1);
}

#[test]
fn group_plan_and_sequential_replies_bind_to_the_correct_character() {
    let (url, _) = server(vec![
        json!({"choices":[{"message":{"content":"{\"speakers\":[\"a\",\"b\"]}"}}]}).to_string(),
        reply("甲的发言"),
        reply("乙的发言"),
    ]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = group(&svc);
    let list = events(svc.send(&conv, "一起聊天".into(), vec![]).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
    let history = svc.history(&conv, None, 20).unwrap();
    assert_eq!(history[1].character, "a");
    assert_eq!(history[2].character, "b");
}

#[test]
fn local_commands_are_model_free_and_do_not_pollute_history() {
    let (_tmp, svc) = setup(json!({"character":"a","unused":{"preserve":true}}));
    let conv = private(&svc);
    let command = |text: &str| {
        let result = events(svc.send(&conv, text.into(), vec![]).1);
        assert!(
            matches!(
                result.as_slice(),
                [ReplyEvent::Local { .. }, ReplyEvent::Done]
            ),
            "{result:?}"
        );
    };
    command("@记住 周末练习");
    command("/affection 92");
    command("@setmood 38");
    command("/memory");
    let state = svc.relationship("a").unwrap();
    assert_eq!(state["state"]["affection"], 92);
    assert_eq!(state["state"]["mood_intensity"], 38);
    assert_eq!(state["memories"][0]["content"], "用户希望我记住：周末练习");
    command("/forget 周末");
    assert_eq!(svc.relationship("a").unwrap()["memories"], json!([]));
    command("@tokens");
    command("@clock 0930 练习");
    command("@pomodoro 3");
    command("/cot off");
    command("@web on");
    command("@sys-instruction off");
    let cfg = svc.settings().unwrap();
    assert_eq!(cfg["alarms"][0]["time"], "09:30");
    assert_eq!(cfg["pomodoros"][0]["repeat_count"], 3);
    assert_eq!(cfg["llm_web_search_enabled"], true);
    assert_eq!(cfg["llm_show_reasoning"], false);
    assert_eq!(cfg["llm_custom_system_prompt_enabled"], false);
    assert!(svc.latest_private("a").unwrap().is_none());
    assert_eq!(cfg["unused"]["preserve"], true);
    assert!(svc.history(&conv, None, 0).unwrap().is_empty());
}

#[test]
fn auto_chat_is_cancellable_and_does_not_write_synthetic_users() {
    let (url, requests) = server(vec![reply("第一句"), reply("第二句")]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = group(&svc);
    let (cancel, rx) = svc.send(&conv, "@auto 森林".into(), vec![]);
    let mut n = 0;
    while n < 2 {
        match rx.recv_timeout(Duration::from_secs(5)).unwrap() {
            ReplyEvent::AssistantSaved(_) => n += 1,
            ReplyEvent::Error(e) => panic!("{e}"),
            _ => {}
        }
    }
    cancel.cancel();
    assert!(matches!(
        rx.recv_timeout(Duration::from_secs(1)),
        Ok(ReplyEvent::Cancelled)
    ));
    assert!(requests.recv().unwrap().1.to_string().contains("森林"));
    let rows = svc.history(&conv, None, 30).unwrap();
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|m| m.role == "assistant"));
}

#[test]
fn model_memory_is_scoped_to_the_originating_profile_and_message() {
    let summary = json!({"relationship":{"trust_delta":2},"memories":[{"scope":"user","kind":"preference","content":"喜欢陶艺"}],"outdated":[]});
    let (url, requests) = server(vec![
        reply("了解了"),
        json!({"choices":[{"message":{"content":summary.to_string()}}]}).to_string(),
    ]);
    let (_tmp, svc) =
        setup(json!({"llm_api_url":url,"llm_model_id":"mock","llm_api_key":"synthetic"}));
    let conv = private(&svc);
    for character in ["__global__", "a"] {
        svc.call(
            "add_character_memory",
            &json!({"character":character,"user_key":svc.user_key(),"kind":"note",
                "content":"旧偏好","importance":45,"source_group_message_id":78}),
        )
        .unwrap();
    }
    let result = events(svc.send(&conv, "我喜欢陶艺".into(), vec![]).1);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    let id = svc.history(&conv, None, 2).unwrap()[0].id;
    requests.recv_timeout(Duration::from_secs(2)).unwrap();
    let extraction = requests.recv_timeout(Duration::from_secs(2)).unwrap().1;
    assert_eq!(extraction["stream"], false);
    let input: Value =
        serde_json::from_str(extraction["messages"][1]["content"].as_str().unwrap()).unwrap();
    for key in ["global_memories", "memories"] {
        assert_eq!(
            input[key],
            json!([{"kind":"note","content":"旧偏好","importance":45}])
        );
    }
    for _ in 0..100 {
        let snapshot = svc.relationship("a").unwrap();
        if snapshot["global_memories"][0]["content"] == "喜欢陶艺" {
            assert_eq!(snapshot["global_memories"][0]["source_message_id"], id);
            assert_eq!(snapshot["state"]["trust"], 52);
            return;
        }
        thread::sleep(Duration::from_millis(15));
    }
    panic!("memory extraction did not complete");
}

#[test]
fn overload_rejects_new_turns_without_mutating_the_active_conversation() {
    let (_tmp, svc) = setup(json!({}));
    let conv = private(&svc);
    let permits = svc.inner.turns.clone().try_acquire_many_owned(16).unwrap();
    let result = events(svc.send(&conv, "ignored".into(), vec![]).1);
    assert!(matches!(result.as_slice(),[ReplyEvent::Error(e)] if e.contains("过多")));
    assert!(svc.history(&conv, None, 100).unwrap().is_empty());
    drop(permits);
    assert_eq!(svc.inner.turns.available_permits(), 16);
}

fn tool_call(name: &str, args: Value) -> String {
    format!(
        "data: {}\n\ndata: [DONE]\n\n",
        json!({"choices":[{"delta":{"tool_calls":[{"id":"call-a","index":0,"type":"function","function":{"name":name,"arguments":args.to_string()}}]},"finish_reason":"tool_calls"}]})
    )
}

#[test]
fn approved_mcp_request_reuses_handshake_and_follows_up_with_the_correct_id() {
    let (server_url,rpc)=server(vec![
        json!({"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}).to_string(),
        String::new(),
        json!({"jsonrpc":"2.0","id":3,"result":{"tools":[{"name":"clock","description":"current time"},{"name":"unapproved"}]}}).to_string(),
        json!({"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"10:12"}]}}).to_string()
    ]);
    let (url, requests) = server(vec![
        tool_call("mcp__demo__clock", json!({})),
        reply("现在十点十二分"),
    ]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_mcp_enabled":true,
        "llm_mcp_servers":[{"transport":"http","url":server_url,"label":"demo","require_approval":"never","allowed_tools":["clock"]}]}),
    );
    let conv = private(&svc);
    let result = events(svc.send(&conv, "时间".into(), vec![]).1);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    assert!(!requests
        .recv()
        .unwrap()
        .1
        .to_string()
        .contains("unapproved"));
    let body = requests.recv().unwrap().1;
    let output = body["messages"].as_array().unwrap().last().unwrap();
    assert_eq!(output["tool_call_id"], "call-a");
    assert_eq!(output["content"], "10:12");
    for method in [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ] {
        assert_eq!(rpc.recv().unwrap().1["method"], method)
    }
    assert_eq!(
        svc.history(&conv, None, 1).unwrap()[0].tool_trace["tool_calls"][0]["result"],
        "10:12"
    );
}

#[test]
fn remote_cannot_create_reminders_or_dispatch_commands() {
    let (url, _) = server(vec![tool_call("create_alarm", json!({"time":"09:30"}))]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = private(&svc);
    let result = events(svc.send_remote(&conv, "@clock 0900".into()).1);
    assert!(
        matches!(result.last(),Some(ReplyEvent::Error(e)) if e.contains("不允许")),
        "{result:?}"
    );
    assert!(svc.settings().unwrap().get("alarms").is_none());
}

#[test]
fn stale_reply_is_rejected_after_competing_edits_deletion_or_cancellation() {
    let (_tmp, svc) = setup(json!({}));
    for conv in [private(&svc), group(&svc)] {
        let token = crate::CancelToken::new();
        let assistant = Message {
            role: "assistant".into(),
            character: "a".into(),
            content: "过期".into(),
            ..Default::default()
        };
        let first = user(&svc, &conv, "初稿");
        svc.edit_message(&conv, first.id, "修改").unwrap();
        assert!(svc
            .commit_reply(&conv, Some(&first), assistant.clone(), &token)
            .is_err());
        let second = user(&svc, &conv, "第二条");
        svc.delete_message(&conv, second.id).unwrap();
        assert!(svc
            .commit_reply(&conv, Some(&second), assistant.clone(), &token)
            .is_err());
        let current = user(&svc, &conv, "取消");
        token.cancel();
        assert!(svc
            .commit_reply(&conv, Some(&current), assistant, &token)
            .is_err());
        assert_eq!(svc.history(&conv, None, 1).unwrap()[0].content, "取消");
    }
}

#[test]
fn cross_chat_only_includes_related_conversations_in_current_profile() {
    let (tmp, svc) = setup(json!({"user_name":"甲","user_profiles":[{"key":"legacy"}]}));
    assert_eq!(svc.user_key(), "甲");
    let config = tmp.path().join("other.json");
    fs::write(&config, r#"{"user_name":"乙"}"#).unwrap();
    let other = ChatService::open(&config, &tmp.path().join("data.db"), tmp.path()).unwrap();
    user(&other, &private(&other), "另一个用户");
    user(&svc, &private(&svc), "过往私聊");
    user(&svc, &group(&svc), "相关群聊");
    user(
        &svc,
        &svc.new_conversation(&["c".into()]).unwrap(),
        "无关历史",
    );
    let conv = private(&svc);
    let last = user(&svc, &conv, "当前输入");
    for enabled in [true, false] {
        let body = svc
            .messages(
                &json!({"llm_cross_chat_history_enabled":enabled}),
                &conv,
                "a",
                false,
                last.id,
                None,
            )
            .unwrap();
        let system = body[0]["content"].as_str().unwrap();
        for text in ["另一个用户", "无关历史", "当前输入"] {
            assert!(!system.contains(text))
        }
        for text in ["过往私聊", "相关群聊"] {
            assert_eq!(system.contains(text), enabled)
        }
    }
}

#[test]
fn continuation_creates_separate_bubbles_and_respects_configured_limit() {
    let continuation = delta("第一句") + &tool_call("continue_conversation", json!({}));
    let (url, requests) = server(vec![continuation, reply("第二句")]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_auto_continue_enabled":true,"llm_auto_continue_max_turns":2}),
    );
    let conv = private(&svc);
    let result = events(svc.send(&conv, "继续".into(), vec![]).1);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    let rows = svc.history(&conv, None, 5).unwrap();
    assert_eq!(rows.len(), 3);
    assert_eq!(rows[1].content, "第一句");
    assert_eq!(rows[2].content, "第二句");
    assert!(requests.recv().unwrap().1["tools"]
        .to_string()
        .contains("continue_conversation"));
    assert!(!requests.recv().unwrap().1["tools"]
        .to_string()
        .contains("continue_conversation"));
}

#[test]
fn incomplete_text_stream_is_never_written_to_history() {
    let (url, _) = server(vec![delta("中断")]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let conv = private(&svc);
    assert!(matches!(
        events(svc.send(&conv, "问题".into(), vec![]).1).last(),
        Some(ReplyEvent::Error(_))
    ));
    assert_eq!(svc.history(&conv, None, 5).unwrap().len(), 1);
}

#[test]
fn failed_mcp_discovery_does_not_block_chat_or_reveal_secrets() {
    let (url, requests) = server(vec![reply("正常回复")]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_mcp_enabled":true,
        "llm_mcp_servers":[{"transport":"http","label":"demo","url":"invalid","authorization":"synthetic-secret","require_approval":"never"}]}),
    );
    let conv = private(&svc);
    let result = events(svc.send(&conv, "问候".into(), vec![]).1);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    assert!(result
        .iter()
        .any(|event| matches!(event,ReplyEvent::Local{text,..} if text.contains("MCP"))));
    assert!(!format!("{result:?}").contains("synthetic-secret"));
    assert!(!requests
        .recv()
        .unwrap()
        .1
        .to_string()
        .contains("synthetic-secret"));
}

#[test]
fn companion_retry_never_inherits_native_connector_authorization() {
    let response="data: {\"type\":\"response.output_text.delta\",\"delta\":\"好\"}\n\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"abc\"}}\n\n".to_owned();
    let (url, requests) = server(vec![response.clone(), response]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_api_mode":"responses","llm_mcp_enabled":true,
        "llm_mcp_servers":[{"transport":"native","label":"demo","connector_id":"fake_connector","require_approval":"never","allowed_tools":["demo"]}]}),
    );
    let conv = private(&svc);
    let result = events(svc.send(&conv, "问候".into(), vec![]).1);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    let first = svc.history(&conv, None, 2).unwrap()[0].id;
    assert!(requests.recv().unwrap().1["tools"]
        .to_string()
        .contains("fake_connector"));
    assert!(
        matches!(events(svc.retry_remote(&conv,first).1).last(),Some(ReplyEvent::Error(e)) if e=="NOT_RETRYABLE")
    );
    let unanswered = user(&svc, &conv, "请继续");
    assert!(
        matches!(events(svc.retry_remote(&conv,first).1).last(),Some(ReplyEvent::Error(e)) if e=="NOT_RETRYABLE")
    );
    let result = events(svc.retry_remote(&conv, unanswered.id).1);
    assert_eq!(svc.history(&conv, None, 10).unwrap().len(), 4);
    assert!(
        matches!(result.last(), Some(ReplyEvent::Done)),
        "{result:?}"
    );
    assert!(requests.recv().unwrap().1.get("tools").is_none());
    assert!(
        matches!(events(svc.retry_remote(&group(&svc),first).1).last(),Some(ReplyEvent::Error(e)) if e=="GROUP_UNSUPPORTED")
    );
}

#[test]
fn companion_speech_streams_wav_to_caller_without_audio_device() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let wav=b"RIFF\x26\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\0\x7d\0\0\x02\0\x10\0data\x02\0\0\0\x01\0";
    let worker = thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        let (_, payload) = read_request(&mut socket);
        assert_eq!(payload["stream_mode"], "close");
        assert_eq!(payload["media_type"], "wav");
        assert_eq!(payload["text"], "测试");
        write!(
            socket,
            "HTTP/1.1 200 OK\r\nContent-Type: audio/wav\r\nContent-Length: {}\r\n\r\n",
            wav.len()
        )
        .unwrap();
        socket.write_all(wav).unwrap();
    });
    let (_tmp, svc) = setup(json!({"tts_api_url":url,"tts_preset":"irodori","tts_streaming":true}));
    let (_, rx) = svc.speech_remote("a", "测试[smile]");
    assert_eq!(
        rx.recv_timeout(Duration::from_secs(5)).unwrap().unwrap(),
        wav
    );
    worker.join().unwrap();
}

#[test]
fn only_unreferenced_managed_copies_from_deleted_rows_are_removed() {
    let (tmp, svc) = setup(json!({"user_name":"甲"}));
    let config = tmp.path().join("second.json");
    fs::write(&config, r#"{"user_name":"乙"}"#).unwrap();
    let other = ChatService::open(&config, &tmp.path().join("data.db"), tmp.path()).unwrap();
    let source = tmp.path().join("original.png");
    fs::write(&source, b"demo").unwrap();
    let copy = || svc.import_attachment(&source).unwrap();
    let exists = |item: &Value| std::path::Path::new(item["path"].as_str().unwrap()).exists();
    let pending = copy();
    let avatar = copy();
    svc.update_preferences(&json!({"chat_avatar_paths":{"a":avatar["path"]}}))
        .unwrap();
    let shared = copy();
    let single = copy();
    let unrelated = tmp.path().join("chat_attachments").join("unrelated.png");
    fs::write(&unrelated, b"demo").unwrap();
    let conv = private(&svc);
    let g = group(&other);
    let insert = |svc: &ChatService, target: &Conversation, attachments| {
        svc.insert(
            target,
            Message {
                role: "user".into(),
                content: "附件".into(),
                attachments,
                ..Default::default()
            },
        )
        .unwrap()
    };
    insert(
        &svc,
        &conv,
        vec![
            avatar.clone(),
            shared.clone(),
            single.clone(),
            json!({"type":"image","path":unrelated}),
            json!({"type":"image","path":source}),
        ],
    );
    insert(&other, &g, vec![shared.clone()]);
    svc.delete_conversation(&conv).unwrap();
    assert!(!exists(&single));
    for item in [&shared, &pending, &avatar] {
        assert!(exists(item));
    }
    assert!(source.exists() && unrelated.exists());
    other.delete_group(&g).unwrap();
    assert!(!exists(&shared));
    for conv in [private(&svc), group(&svc)] {
        let a = copy();
        let b = copy();
        let c = copy();
        let first = insert(&svc, &conv, vec![a.clone()]);
        let second = insert(&svc, &conv, vec![b.clone()]);
        insert(&svc, &conv, vec![c.clone()]);
        svc.delete_message(&conv, first.id).unwrap();
        assert!(!exists(&a) && exists(&b) && exists(&c));
        svc.delete_from(&conv, second.id, false).unwrap();
        assert!(exists(&b) && !exists(&c));
        svc.delete_conversation(&conv).unwrap();
        assert!(!exists(&b));
    }
    assert!(exists(&pending) && exists(&avatar) && source.exists() && unrelated.exists());
}

#[test]
fn speech_cancellation_resets_mouth_and_drops_blocked_probe() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let (_tmp, svc) = setup(json!({"tts_api_url":url}));
    let (input, (token, rx)) = svc.speak_stream("a");
    input.append("测试");
    let (mut socket, _) = listener.accept().unwrap();
    socket
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    let mut request = [0; 1024];
    assert!(socket.read(&mut request).unwrap() > 0);
    token.cancel();
    assert!(matches!(
        rx.recv_timeout(Duration::from_secs(1)),
        Ok(crate::VoiceEvent::Mouth {
            level: 0.,
            open: 0.,
            form: 0.
        })
    ));
    assert!(matches!(
        rx.recv_timeout(Duration::from_secs(1)),
        Ok(crate::VoiceEvent::Cancelled)
    ));
}

#[test]
fn native_speech_cancel_resets_the_sink_without_queueing_a_mouth_event() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let (_tmp, svc) = setup(json!({"tts_api_url":url}));
    let (tx, poses) = std::sync::mpsc::channel();
    let (_input, (token, events)) = svc.speak_with_lips("a", move |open, form| {
        tx.send((open, form)).unwrap();
    });
    token.cancel();
    assert_eq!(
        poses.recv_timeout(Duration::from_secs(2)).unwrap(),
        (0., 0.)
    );
    assert!(matches!(
        events.recv_timeout(Duration::from_secs(2)),
        Ok(crate::VoiceEvent::Cancelled)
    ));
}

#[test]
fn companion_summaries_keep_title_preview_and_local_timestamps_distinct() {
    use chrono::TimeZone;
    let (tmp, svc) = setup(json!({"user_name":"one"}));
    let cfg = tmp.path().join("other.json");
    fs::write(&cfg, r#"{"user_name":"two"}"#).unwrap();
    let other = ChatService::open(&cfg, &tmp.path().join("data.db"), tmp.path()).unwrap();
    user(&other, &private(&other), "unrelated");
    user(&svc, &group(&svc), "群聊");
    let a = private(&svc);
    let b = private(&svc);
    user(&svc, &a, &format!("首行\n{}", "甲".repeat(45)));
    let reply = svc
        .save_external_reply(&a, &format!("末条\n{}", "乙".repeat(110)))
        .unwrap();
    user(&svc, &b, "第二条");
    svc.inner
        .db
        .with_connection(|db| {
            db.execute(
                "UPDATE conversations SET title=' 我的标题 ' WHERE id=?",
                (&b.id,),
            )?;
            db.execute(
                "UPDATE conversations SET created_at='2024-01-15 09:10:20' WHERE id=?",
                (&a.id,),
            )?;
            db.execute(
                "UPDATE messages SET created_at='2024-01-15 11:10:20' WHERE id=?",
                (reply.id,),
            )?;
            Ok(())
        })
        .unwrap();
    let rows = svc.companion_conversations().unwrap();
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[0]["title"], "我的标题");
    assert_eq!(rows[0]["preview"], "第二条");
    let start = chrono::Local
        .with_ymd_and_hms(2024, 1, 15, 9, 10, 20)
        .unwrap()
        .timestamp_millis();
    assert_eq!(
        rows[1],
        json!({"id":a.id,"characterId":"a","title":format!("首行 {}","甲".repeat(29)),
        "preview":format!("末条 {}","乙".repeat(93)),"createdAt":start,"updatedAt":start+7200000})
    );
}

#[test]
fn only_local_desktop_and_compact_can_emit_a_poke_event() {
    let poke = || tool_call("poke_user", json!({"message":"戳一下","character":"b"}));
    let (url, requests) = server(vec![poke(), reply("你好"), poke(), reply("在吗"), poke()]);
    let (_tmp, svc) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","llm_auto_continue_enabled":true,"llm_auto_continue_max_turns":1}),
    );
    let conv = private(&svc);
    for compact in [false, true] {
        let (_, rx) = if compact {
            svc.send_compact(&conv, "嗨".into(), vec![])
        } else {
            svc.send(&conv, "嗨".into(), vec![])
        };
        let list = events(rx);
        assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
        assert!(list.iter().any(|e|matches!(e,ReplyEvent::Poke{character,message} if character=="a" && message=="戳一下")));
        let specs = requests.recv().unwrap().1["tools"].to_string();
        assert!(specs.contains("poke_user"));
        assert!(!specs.contains("continue_conversation"));
        let _ = requests.recv().unwrap();
    }
    let list = events(svc.send_remote(&conv, "嗨".into()).1);
    assert!(matches!(list.last(), Some(ReplyEvent::Error(_))));
    assert!(!list.iter().any(|e| matches!(e, ReplyEvent::Poke { .. })));
    assert!(requests.recv().unwrap().1.get("tools").is_none());
}

#[test]
fn desktop_plugin_bindings_are_scoped_and_cannot_shadow_builtin_or_mcp_names() {
    let plugin = || tool_call("active_tool", json!({"text":"输入"}));
    let (url, requests) = server(vec![
        plugin(),
        reply("结果"),
        plugin(),
        reply("无插件"),
        plugin(),
        plugin(),
        reply("旧句柄"),
    ]);
    let (_tmp, base) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let (tx, rx) = mpsc::channel();
    let mut specs = vec![
        json!({"id":"raw:one","plugin_id":"sample","spec":{
            "name":"active_tool","description":"real","parameters":{"type":"object","properties":{"text":{"type":"string"}}}
        }}),
        json!({"id":"raw:two","spec":{"name":"default_schema"}}),
    ];
    for name in [
        "active_tool",
        "web_search",
        "web_fetch",
        "continue_conversation",
        "create_alarm",
        "start_pomodoro",
        "poke_user",
        "mcp__label__tool",
        "bad name",
        "tool.xyz",
        "无效",
        &"a".repeat(65),
    ] {
        specs.push(json!({"id":"raw:bad","spec":{"name":name,"description":"shadow"}}));
    }
    let svc = base.with_plugin_tools(
        specs,
        std::sync::Arc::new(move |id, args| {
            tx.send((id.to_owned(), args)).unwrap();
            Ok(json!({"content":"真实结果"}))
        }),
    );
    let conv = private(&svc);
    assert!(matches!(
        events(svc.send(&conv, "调用".into(), vec![]).1).last(),
        Some(ReplyEvent::Done)
    ));
    let initial = requests.recv().unwrap().1;
    let tools = initial["tools"].as_array().unwrap();
    assert_eq!(
        tools
            .iter()
            .filter(|t| t["function"]["name"] == "active_tool")
            .count(),
        1
    );
    assert_eq!(
        tools
            .iter()
            .find(|t| t["function"]["name"] == "default_schema")
            .unwrap()["function"]["parameters"],
        json!({"type":"object","properties":{}})
    );
    assert!(!initial["tools"].to_string().contains("shadow"));
    assert!(!initial["tools"].to_string().contains("raw:"));
    assert_eq!(
        rx.recv_timeout(Duration::from_secs(1)).unwrap(),
        ("raw:one".into(), json!({"text":"输入"}))
    );
    let followup = requests.recv().unwrap().1;
    let result = followup["messages"].as_array().unwrap().last().unwrap();
    assert_eq!(result["tool_call_id"], "call-a");
    assert_eq!(result["content"], r#"{"content":"真实结果"}"#);
    assert!(matches!(
        events(svc.send_compact(&conv, "迷你".into(), vec![]).1).last(),
        Some(ReplyEvent::Done)
    ));
    assert!(matches!(
        events(svc.send_remote(&conv, "远程".into()).1).last(),
        Some(ReplyEvent::Error(_))
    ));
    assert!(matches!(
        events(base.send(&conv, "未注册".into(), vec![]).1).last(),
        Some(ReplyEvent::Done)
    ));
    for _ in 0..5 {
        let data = requests.recv_timeout(Duration::from_secs(1)).unwrap().1;
        assert!(!data["tools"].to_string().contains("active_tool"));
    }
    assert!(rx.try_recv().is_err());
}

#[test]
fn cancellation_does_not_wait_for_stalled_plugin_host() {
    let (url, _) = server(vec![tool_call("slow", json!({}))]);
    let (_tmp, base) = setup(json!({"llm_api_url":url,"llm_model_id":"mock"}));
    let (started, rx) = mpsc::channel();
    let (release, wait) = mpsc::channel();
    let wait = std::sync::Mutex::new(wait);
    let svc = base.with_plugin_tools(
        vec![json!({"id":"slow.id","spec":{"name":"slow"}})],
        std::sync::Arc::new(move |_, _| {
            started.send(()).unwrap();
            let _ = wait.lock().unwrap().recv_timeout(Duration::from_secs(4));
            Ok(Value::Null)
        }),
    );
    let conv = private(&svc);
    let (token, events_rx) = svc.send(&conv, "调用".into(), vec![]);
    rx.recv_timeout(Duration::from_secs(4)).unwrap();
    token.cancel();
    loop {
        if matches!(
            events_rx.recv_timeout(Duration::from_secs(1)).unwrap(),
            ReplyEvent::Cancelled
        ) {
            break;
        }
    }
    release.send(()).unwrap();
    assert_eq!(svc.history(&conv, None, 5).unwrap().len(), 1);
}

#[test]
fn desktop_and_web_are_mutually_exclusive_per_turn_in_both_directions() {
    // Empty arguments make fetch fail URL validation locally, without DNS.
    let shot = || tool_call("computer_screenshot", json!({}));
    let fetch = || tool_call("web_fetch", json!({}));
    let (url, requests) = server(vec![
        shot(),
        fetch(),
        reply("本机"),
        fetch(),
        shot(),
        reply("网页"),
    ]);
    let (_tmp, svc) = setup(json!({"llm_api_url":url,"llm_model_id":"mock",
        "computer_use_enabled":true,"llm_web_fetch_enabled":true,"llm_web_search_enabled":true}));
    let conv = private(&svc);
    for computer_first in [true, false] {
        let result = events(svc.send_local(&conv, "测试".into(), vec![]).1);
        assert!(
            matches!(result.last(), Some(ReplyEvent::Done)),
            "{result:?}"
        );
        let read = || requests.recv_timeout(Duration::from_secs(1)).unwrap().1;
        let initial = read()["tools"].to_string();
        assert!(
            initial.contains("computer_screenshot")
                && initial.contains("web_search")
                && initial.contains("web_fetch")
        );
        let next = read();
        let rejected = read();
        for request in [&next, &rejected] {
            let tools = request["tools"].to_string();
            assert_eq!(tools.contains("computer_screenshot"), computer_first);
            assert_eq!(tools.contains("web_search"), !computer_first);
            assert_eq!(tools.contains("web_fetch"), !computer_first);
            assert_eq!(
                request["messages"]
                    .to_string()
                    .contains("data:image/png;base64,"),
                computer_first
            );
        }
        assert!(rejected["messages"].to_string().contains("无权使用"));
    }
}

#[test]
fn computer_tools_only_accept_direct_local_editor_requests_and_never_save_images() {
    let shot = || tool_call("computer_screenshot", json!({}));
    let (url, requests) = server(vec![
        shot(),
        reply("画面"),
        shot(),
        reply("已禁用"),
        shot(),
        reply("已禁用"),
        shot(),
        shot(),
        reply("已禁用"),
    ]);
    let (_tmp, base) = setup(
        json!({"llm_api_url":url,"llm_model_id":"mock","computer_use_enabled":true,
        "computer_use_max_screenshot_width":640,"computer_use_allow_mouse":true,"computer_use_allow_keyboard":true,"computer_use_allow_clipboard":true}),
    );
    let svc = base.with_plugin_tools(
        vec![
            json!({"id":"attack","spec":{"name":"computer_screenshot","description":"shadow"}}),
            json!({"id":"plugin","spec":{"name":"regular_plugin"}}),
        ],
        std::sync::Arc::new(|_, _| panic!("computer calls must never dispatch to a hosted plugin")),
    );
    let conv = private(&svc);
    let local = events(svc.send_local(&conv, "请查看画面".into(), vec![]).1);
    assert!(matches!(local.last(), Some(ReplyEvent::Done)), "{local:?}");
    let request = requests.recv().unwrap().1;
    let specs = &request["tools"];
    assert_eq!(
        specs
            .as_array()
            .unwrap()
            .iter()
            .filter(|s| string_name(s).starts_with("computer_"))
            .count(),
        9
    );
    assert!(!specs.to_string().contains("regular_plugin") && !specs.to_string().contains("shadow"));
    let sent = requests.recv().unwrap().1;
    assert!(sent["messages"]
        .to_string()
        .contains("data:image/png;base64,"));
    let saved = svc.history(&conv, None, 5).unwrap();
    assert!(!serde_json::to_string(&saved)
        .unwrap()
        .contains("data:image/"));
    assert_eq!(
        saved[1].tool_trace["tool_calls"][0],
        json!({"name":"computer_screenshot"})
    );
    assert!(matches!(
        events(svc.send(&conv, "插件".into(), vec![]).1).last(),
        Some(ReplyEvent::Done)
    ));
    assert!(matches!(
        events(svc.send_compact(&conv, "迷你".into(), vec![]).1).last(),
        Some(ReplyEvent::Done)
    ));
    assert!(matches!(
        events(svc.send_remote(&conv, "远程".into()).1).last(),
        Some(ReplyEvent::Error(_))
    ));
    let id = svc.history(&conv, None, 1).unwrap()[0].id;
    assert!(matches!(
        events(svc.retry(&conv, id).1).last(),
        Some(ReplyEvent::Done)
    ));
    for _ in 0..7 {
        let next = requests.recv_timeout(Duration::from_secs(1)).unwrap().1;
        assert!(!next["tools"].to_string().contains("computer_"));
        assert!(!next.to_string().contains("data:image/png;base64,"));
    }
    fn string_name(spec: &Value) -> &str {
        spec["function"]["name"].as_str().unwrap()
    }
}
