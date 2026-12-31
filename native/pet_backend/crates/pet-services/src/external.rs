//! Shared external conversation operations. Persist prior to delivery, never mark
//! read until explicitly acknowledged by the sender via the read endpoint.

use crate::context::{number, text, Context};
use pet_db::Result;
use serde_json::{json, Value};

fn label<'a>(v: &'a Value, keys: &[&str], default: &'a str) -> &'a str {
    keys.iter()
        .map(|key| text(&v[key]))
        .find(|s| !s.is_empty())
        .unwrap_or(default)
}

pub(crate) fn preview(content: &str) -> String {
    let flat = content.replace(['\r', '\n'], " ");
    let mut characters = flat.trim().chars();
    let mut body = characters.by_ref().take(80).collect::<String>();
    if characters.next().is_some() {
        body.push_str("...");
    }
    body
}

fn format_overlay(summary: &Value) -> String {
    let mut lines = Vec::new();
    for thread in summary["threads"].as_array().into_iter().flatten().take(5) {
        let name = label(thread, &["thread_name", "thread_id"], "default");
        let platform = label(thread, &["platform"], "chat");
        let unread = number(&thread["unread_count"], 0);
        lines.push(format!("[{platform}] {name}（{unread}）"));
        if let Some(messages) = thread["messages"].as_array() {
            for msg in messages.iter().skip(messages.len().saturating_sub(3)) {
                let sender = label(msg, &["sender_name", "sender_id"], "unknown");
                lines.push(format!("{sender}: {}", preview(text(&msg["content"]))));
            }
        }
    }
    lines.join("\n")
}

fn broadcast(ctx: &Context, event: &Value, summary: &Value, permit: &crate::Permit) -> bool {
    let total = number(&summary["total_unread"], 0);
    if total <= 0 {
        return false;
    }
    let mut overlay = json!({
        "source":label(event, &["platform","source"], "chat"),
        "state":"stream","mode":"replace",
        "title":ctx.tr("ChatIntegration.overlay_title","{count} 条未读消息").replace("{count}", &total.to_string()),
        "text":format_overlay(summary),
        "action":label(event, &["action"], "surprised"),
        "ttl_ms":number(&event["ttl_ms"],9000),
        "anchor_to_pet":true,
    });
    let character = label(event, &["character", "target_character"], "");
    if !character.is_empty() {
        overlay["character"] = json!(character);
    }
    ctx.broadcast("CHAT_EVENT", &overlay, permit)
}

pub(crate) async fn store(ctx: &Context, event: Value, permit: &crate::Permit) -> Result<Value> {
    // Return the event from the worker rather than retaining a second copy
    // of a potentially large OneBot payload over the SQLite operation.
    let (event, mut result) = ctx
        .store
        .with_if(permit, move |db| {
            let mut args = json!({});
            args["event"] = event;
            let result = db.call("add_external_chat_message", &args)?;
            Ok((args["event"].take(), result))
        })
        .await?;
    if permit.valid() && result["duplicate"] != true {
        result["overlay_delivered"] = json!(broadcast(ctx, &event, &result["unread"], permit));
    }
    Ok(result)
}

pub(crate) async fn mark_read(
    ctx: &Context,
    data: &Value,
    permit: &crate::Permit,
) -> Result<Value> {
    let thread = if data["thread_id"].is_null() || data["thread_id"] == "" {
        &data["conversation_id"]
    } else {
        &data["thread_id"]
    };
    let result = ctx
        .store
        .call_if(
            permit,
            "mark_external_chat_read",
            json!({
                "platform":data["platform"], "thread_id":thread,
            }),
        )
        .await?;
    if !permit.valid() {
        return Err(pet_db::Error::Closed);
    }
    ctx.broadcast(
        "CHAT_EVENT",
        &json!({
            "source":"chat","state":"clear","mode":"replace_raw","text":"","ttl_ms":1
        }),
        permit,
    );
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn overlay_is_compact_but_preserves_utf8() {
        let content = "😀".repeat(82);
        let summary = json!({"threads":[{"thread_id":"group","platform":"qq","unread_count":5,
            "messages":[{"content":"older"},{"content":"a\r\nb","sender_name":"Alice"},
                        {"content":"hello","sender_id":"4"},{"content":content}]}]});
        assert_eq!(
            format_overlay(&summary),
            format!(
                "[qq] group（5）\nAlice: a  b\n4: hello\nunknown: {}...",
                "😀".repeat(80)
            )
        );
    }
}
