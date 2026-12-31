//! Computer-use tests use the in-memory desktop under cfg(test). No platform
//! captures or input events are allowed in these tests.
use super::*;

#[derive(Clone, Copy, Debug)]
enum Protocol {
    Chat,
    Responses,
    Stateless,
}

const MODES: [Protocol; 3] = [Protocol::Chat, Protocol::Responses, Protocol::Stateless];

impl Protocol {
    fn frame(self, items: &[(&str, Value)]) -> String {
        let calls = items.iter().enumerate().map(|(i, (name,args))| {
            let id=format!("call-{i}");
            let args=args.to_string();
            match self {
                Self::Chat => json!({"index":i,"id":id,"type":"function","function":{"name":name,"arguments":args}}),
                _ => json!({"type":"function_call","name":name,"arguments":args,"call_id":id,"id":id}),
            }
        }).collect::<Vec<_>>();
        let event = match self {
            Self::Chat => {
                json!({"choices":[{"delta":{"tool_calls":calls},"finish_reason":"tool_calls"}]})
            }
            _ => {
                let mut response = json!({"output":calls});
                if matches!(self, Self::Responses) {
                    response["id"] = json!("opaque-session");
                }
                json!({"type":"response.completed","response":response})
            }
        };
        format!("data: {event}\n\ndata: [DONE]\n\n")
    }

    fn config(self, url: &str) -> Value {
        json!({"character":"a","llm_api_url":url,"llm_model_id":"mock",
        "llm_api_mode":if matches!(self,Self::Chat) {"chat"}else{"responses"},
        "computer_use_enabled":true,"computer_use_allow_screenshot":true,
        "computer_use_allow_mouse":true,"computer_use_allow_keyboard":true,
        "computer_use_max_screenshot_width":640,"computer_use_send_screenshots":false})
    }
}

#[test]
fn screenshot_is_not_mouse_authority_until_sent_and_is_private_in_all_modes() {
    for mode in MODES {
        let first = mode.frame(&[
            ("computer_screenshot", json!({})),
            ("computer_move", json!({"x":10,"y":10})),
            ("computer_type", json!({"text":"private-keyboard"})),
        ]);
        let (url, requests) = server(vec![first, reply("ok")]);
        let (_tmp, svc) = setup(mode.config(&url));
        let conv = private(&svc);
        let list = events(svc.send_local(&conv, "fixture".into(), vec![]).1);
        assert!(
            matches!(list.last(), Some(ReplyEvent::Done)),
            "{mode:?} {list:?}"
        );
        let first = requests.recv().unwrap().1;
        let second = requests.recv().unwrap().1;
        assert!(!first.to_string().contains("data:image"));
        assert!(second.to_string().contains("data:image/png;base64,"));
        assert!(second.to_string().contains("请等待本批截图返回后再操作"));
        if matches!(mode, Protocol::Responses) {
            assert_eq!(second["previous_response_id"], "opaque-session");
        }
        let history = svc.history(&conv, None, 10).unwrap();
        let trace = &history[1].tool_trace["tool_calls"];
        assert_eq!(
            trace,
            &json!([{"name":"computer_screenshot"},{"name":"computer_move"},{"name":"computer_type"}])
        );
        for private in ["private-keyboard", "data:image", "base64", "请等待本批"] {
            assert!(!format!("{history:?}").contains(private));
        }
    }
}

fn respond(socket: &mut TcpStream, status: u16, data: &str) {
    write!(socket,"HTTP/1.1 {status} Status\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",data.len()).unwrap();
}

#[test]
fn provider_echo_and_permission_revocation_prevent_replay_or_leaks() {
    for mode in MODES {
        for reject in [false, true] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("http://{}/v1", listener.local_addr().unwrap());
            let cfg = mode.config(&url);
            let (tmp, svc) = setup(cfg.clone());
            let conv = private(&svc);
            let (cancel, rx) = svc.send_local(&conv, "test".into(), vec![]);
            let wait = |listener: &TcpListener| {
                listener.set_nonblocking(true).unwrap();
                let end = std::time::Instant::now() + Duration::from_secs(5);
                loop {
                    match listener.accept() {
                        Ok((s, _)) => {
                            s.set_nonblocking(false).unwrap();
                            return s;
                        }
                        Err(e)
                            if e.kind() == std::io::ErrorKind::WouldBlock
                                && std::time::Instant::now() < end =>
                        {
                            thread::sleep(Duration::from_millis(5))
                        }
                        Err(e) => {
                            cancel.cancel();
                            panic!("unexpected provider failure {e}");
                        }
                    }
                }
            };
            let mut one = wait(&listener);
            assert!(!read_request(&mut one).1.to_string().contains("data:image"));
            respond(
                &mut one,
                200,
                &mode.frame(&[("computer_screenshot", json!({}))]),
            );
            let mut two = wait(&listener);
            let body = read_request(&mut two).1;
            assert!(body.to_string().contains("data:image/png;base64,"));
            if reject {
                respond(
                    &mut two,
                    400,
                    &json!({"error":{"message":body.to_string()}}).to_string(),
                );
            } else {
                let mut revoked = cfg;
                revoked["computer_use_allow_screenshot"] = json!(false);
                fs::write(tmp.path().join("config.json"), revoked.to_string()).unwrap();
                respond(&mut two, 200, &mode.frame(&[("unknown_tool", json!({}))]));
            }
            let list = events(rx);
            let Some(ReplyEvent::Error(error)) = list.last() else {
                panic!("Missing terminal failure for {mode:?}");
            };
            assert!(
                error.contains(if reject {
                    "HTTP 400"
                } else {
                    "权限已更改"
                }),
                "{mode:?}: {error}"
            );
            assert!(!format!("{list:?}").contains("data:image"));
            assert!(listener
                .accept()
                .is_err_and(|e| e.kind() == std::io::ErrorKind::WouldBlock));
            assert_eq!(svc.history(&conv, None, 10).unwrap().len(), 1);
        }
    }
}

#[test]
fn failed_auxiliary_vision_never_reroutes_pixels_to_main_model() {
    for aux_failure in [
        json!({"choices":[{"message":{"content":""}}]}),
        json!({"error":{"message":"private response"}}),
    ] {
        let (url, requests) = server(vec![
            tool_call("computer_screenshot", json!({})),
            aux_failure.to_string(),
            reply("ok"),
        ]);
        let mut cfg = Protocol::Chat.config(&url);
        cfg["llm_aux_vision_fallback_enabled"] = json!(true);
        cfg["llm_aux_model_id"] = json!("eyes");
        let (_tmp, svc) = setup(cfg);
        let conv = private(&svc);
        let list = events(svc.send_local(&conv, "test".into(), vec![]).1);
        assert!(matches!(list.last(), Some(ReplyEvent::Done)), "{list:?}");
        let (first, aux, last) = (
            requests.recv().unwrap().1,
            requests.recv().unwrap().1,
            requests.recv().unwrap().1,
        );
        assert_eq!(aux["model"], "eyes");
        assert!(aux.to_string().contains("data:image/png;base64,"));
        assert_eq!(last["model"], "mock");
        assert!(last.to_string().contains("快速视觉模型请求失败"));
        for body in [first, last] {
            assert!(!body.to_string().contains("data:image"));
            assert!(!body.to_string().contains("private response"));
        }
    }
}
