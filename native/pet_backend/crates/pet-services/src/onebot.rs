//! OneBot v11 normalization shared by HTTP and forward WebSocket ingress.
use crate::context::{number, text};
use chrono::{Local, TimeZone};
use regex::{Captures, Regex};
use serde_json::{json, Value};
use std::sync::LazyLock;

static CQ: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[CQ:([a-zA-Z]+)(?:,[^\]]*)?\]").expect("constant CQ pattern"));
static AT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\[CQ:at,([^\]]*)\]").expect("constant mention pattern"));

/// QQ identifiers are often numbers in the adapter but strings in Bandori.
pub(crate) fn scalar(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) if n.as_i64() != Some(0) => n.to_string(),
        _ => String::new(),
    }
}

fn first(values: &[&Value], fallback: &str) -> String {
    values
        .iter()
        .map(|value| scalar(value))
        .find(|s| !s.is_empty())
        .unwrap_or_else(|| fallback.to_owned())
}

fn placeholder(kind: &str) -> String {
    match kind {
        "image" => "[图片]",
        "record" => "[语音]",
        "video" => "[视频]",
        "file" => "[文件]",
        "face" | "mface" | "emoji" => "[表情]",
        "reply" => "[引用]",
        "forward" => "[合并转发]",
        "json" | "xml" | "markdown" => "[卡片]",
        "music" => "[音乐]",
        "dice" => "[骰子]",
        "rps" => "[猜拳]",
        "poke" => "[戳一戳]",
        "share" => "[链接]",
        "location" => "[位置]",
        "contact" => "[名片]",
        "at" => "@ ",
        "" => "",
        other => return format!("[{other}]"),
    }
    .into()
}

fn segment(v: &Value) -> String {
    if let Some(value) = v.as_str() {
        return value.into();
    }
    let kind = text(&v["type"]).to_ascii_lowercase();
    let data = &v["data"];
    match kind.as_str() {
        "text" => scalar(&data["text"]),
        "at" => {
            let name = text(&data["name"]);
            if !name.is_empty() {
                return format!("@{name} ");
            }
            match scalar(&data["qq"]).trim() {
                "" => "@ ".into(),
                "all" => "@全体成员 ".into(),
                id => format!("@{id} "),
            }
        }
        kind => placeholder(kind),
    }
}

fn message(v: &Value) -> String {
    if let Some(segments) = v["message"].as_array() {
        let contents = segments.iter().map(segment).collect::<String>();
        if !contents.trim().is_empty() {
            return contents.trim().into();
        }
    }
    for field in ["message", "raw_message"] {
        let s = text(&v[field]);
        if !s.is_empty() {
            return CQ
                .replace_all(s, |c: &Captures| placeholder(&c[1].to_ascii_lowercase()))
                .trim()
                .into();
        }
    }
    first(&[&v["content"], &v["text"]], "").trim().to_owned()
}

pub(crate) fn mentions_self(event: &Value) -> bool {
    let account = scalar(&event["self_id"]);
    if account.is_empty() {
        return false;
    }
    let structured = event["message"].as_array().is_some_and(|segments| {
        segments.iter().any(|s| {
            text(&s["type"]).eq_ignore_ascii_case("at")
                && scalar(&s["data"]["qq"]).trim() == account
        })
    });
    structured
        || AT.captures_iter(text(&event["raw_message"])).any(|cap| {
            cap[1]
                .split(',')
                .filter_map(|arg| arg.split_once('='))
                .any(|(k, v)| k.eq_ignore_ascii_case("qq") && v.eq_ignore_ascii_case(&account))
        })
}

pub(crate) fn normalize(event: Value) -> Option<Value> {
    if !event.is_object() {
        return None;
    }
    let post = text(&event["post_type"]);
    if post.is_empty() {
        return Some(event);
    }
    if !post.eq_ignore_ascii_case("message") {
        return None;
    }
    let body = message(&event);
    if body.is_empty() {
        return None;
    }

    let sender = &event["sender"];
    let id = first(&[&event["user_id"], &sender["user_id"]], "");
    let name = [
        text(&sender["card"]),
        text(&sender["nickname"]),
        &id,
        "unknown",
    ]
    .into_iter()
    .find(|s| !s.is_empty())
    .unwrap_or("unknown");
    let group = scalar(&event["group_id"]);
    let (thread, label, kind) =
        if text(&event["message_type"]).eq_ignore_ascii_case("group") && !group.is_empty() {
            (
                group.clone(),
                first(&[&event["group_name"]], &group),
                "group",
            )
        } else {
            (
                if id.is_empty() {
                    first(&[&event["target_id"]], "private")
                } else {
                    id.clone()
                },
                name.to_owned(),
                "private",
            )
        };
    let mut result = json!({
        "platform":"qq","thread_id":thread,"thread_name":label,"chat_type":kind,
        "sender_id":id,"sender_name":name,"text":body,
        "message_id":first(&[&event["message_id"],&event["message_seq"]],"")
    });
    let epoch = number(&event["time"], 0);
    if epoch != 0 || event["time"] == "0" {
        if let Some(time) = Local.timestamp_opt(epoch, 0).single() {
            result["timestamp"] = json!(time.format("%Y-%m-%d %H:%M:%S").to_string());
        }
    }
    result["raw_event"] = event;
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_reference() {
        let rows: Vec<Value> = serde_json::from_str(include_str!("../tests/onebot.json")).unwrap();
        assert!(rows.len() >= 30);
        for row in rows {
            assert_eq!(
                mentions_self(&row["event"]),
                row["mentioned"].as_bool().unwrap(),
                "{}",
                row["case"]
            );
            assert_eq!(
                normalize(row["event"].clone()).unwrap_or_default(),
                row["normalized"],
                "{}",
                row["case"]
            );
        }
    }
}
