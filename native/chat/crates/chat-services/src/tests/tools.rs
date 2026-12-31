use super::*;
use crate::{tools::Tools, CancelToken};
use pet_llm::Call;
use reqwest::Client;

fn call(name: &str, args: &str) -> Call {
    Call {
        name: name.into(),
        arguments: args.into(),
        ..Default::default()
    }
}

#[tokio::test]
async fn malformed_arguments_and_untrusted_remote_calls_never_dispatch() {
    let cfg = json!({
        "llm_mcp_enabled":true, "computer_use_enabled":true,
        "llm_web_search_enabled":true, "llm_web_fetch_enabled":true,
        "llm_auto_continue_enabled":true, "llm_auto_continue_max_turns": 1e220
    });
    let (tmp, svc) = setup(cfg.clone());
    let client = Client::new();
    let token = CancelToken::new();
    for responses in [true, false] {
        let mut local = Tools::new(&cfg, tmp.path(), false, responses)
            .await
            .unwrap();
        let mut remote = Tools::new(&cfg, tmp.path(), true, responses).await.unwrap();
        let mut body = json!({});
        remote.apply(&mut body, responses);
        assert!(remote.empty() && body.get("tools").is_none());
        local.apply(&mut body, responses);
        let specs = body["tools"].to_string();
        for builtin in [
            "web_search",
            "web_fetch",
            "create_alarm",
            "start_pomodoro",
            "continue_conversation",
        ] {
            assert!(specs.contains(builtin), "{builtin}");
        }

        for name in [
            "create_alarm",
            "start_pomodoro",
            "mcp__server__tool",
            "computer_click",
            "web_search",
            "web_fetch",
            "poke_user",
            "continue_conversation",
            "plugin_command",
        ] {
            let denied = remote
                .execute(&svc, &client, &call(name, "{}"), &token)
                .await
                .unwrap_err();
            assert!(denied.contains("无权"), "{name}: {denied}");
            for args in [r#"{"value":"#, "[1]", "42", "null"] {
                let error = local
                    .execute(&svc, &client, &call(name, args), &token)
                    .await
                    .unwrap_err();
                assert!(
                    error.contains(if args == "{\"value\":" {
                        "合法 JSON"
                    } else {
                        "对象"
                    }),
                    "{name}: {error}"
                );
                assert!(local.changes.is_none() && local.poke.is_none());
            }
        }
        assert_eq!(svc.settings().unwrap(), cfg);
        let continuation = call("continue_conversation", "{}");
        for remaining in (0..4).rev() {
            let reply = local
                .execute(&svc, &client, &continuation, &token)
                .await
                .unwrap();
            assert!(reply.contains(&format!("剩余 {remaining} 次")));
        }
        assert!(local
            .execute(&svc, &client, &continuation, &token)
            .await
            .is_err());
    }
}
