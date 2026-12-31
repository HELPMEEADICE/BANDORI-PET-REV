//! Shared v1 message policy. Inbound producers may request a stronger lane
//! (Chat sends actions reliably). The broker chooses the outbound lane itself.
use crate::Envelope;
use serde::Serialize;
use serde_json::Value;

pub fn is_control(line: &str) -> bool {
    line == "SHUTDOWN"
        || [
            "SETTINGS\t",
            "SCREEN_STATUS\t",
            "SCREEN_HISTORY\t",
            "SCREEN_SETTINGS_ACK\t",
            "CHAT_INTERACTION\t",
            "NATIVE_MUSIC_SOURCE\t",
            "FOCUS_CHAT",
            "FOCUS_SETTINGS",
            "CLOSE_SETTINGS",
            "OPEN_CHAT",
            "SHOW_COSTUMES",
        ]
        .iter()
        .any(|p| line.starts_with(p))
}

pub fn is_reliable(line: &str) -> bool {
    if let Some(data) = line.strip_prefix("NATIVE_CONTROL\t") {
        return !serde_json::from_str::<Value>(data).is_ok_and(|v| v["command"] == "music_scale");
    }
    is_control(line)
        || [
            "REGISTER\t",
            "UNREGISTER\t",
            "SCREEN_SETTINGS_QUERY\t",
            "PEER_OFFLINE\t",
            "PEER_DRAG_END\t",
            "MODEL\t",
            "LAUNCH",
            "EXIT",
            "OPEN_SETTINGS",
            "POKE_USER\t",
            "CHAT_EVENT\t",
            "REMINDER_EVENT\t",
            "NATIVE_EVENT\t",
            "OUTFIT_DESCRIPTION\t",
        ]
        .iter()
        .any(|p| line.starts_with(p))
}

// Avoid cloning the sender, line and exclusion on every broadcast.
#[derive(Serialize)]
struct Wire<'a> {
    sender: &'a str,
    exclude: &'a str,
    line: &'a str,
    message_id: &'a str,
    reliable: bool,
}

pub fn encode(sender: &str, line: &str, exclude: &str, message_id: &str, reliable: bool) -> String {
    let mut out = Vec::new();
    if encode_into(&mut out, sender, line, exclude, message_id, reliable).is_err() {
        return String::new();
    }
    String::from_utf8(out).unwrap_or_default()
}

pub fn encode_into(
    out: &mut Vec<u8>,
    sender: &str,
    line: &str,
    exclude: &str,
    message_id: &str,
    reliable: bool,
) -> serde_json::Result<()> {
    out.clear();
    serde_json::to_writer(
        out,
        &Wire {
            sender,
            exclude,
            line: line.trim_end_matches(['\r', '\n']),
            message_id,
            reliable,
        },
    )
}

/// The public legacy queue API also accepts bare lines. The router never
/// interprets those as authenticated envelopes.
pub fn decode_legacy(raw: &str) -> Envelope {
    let mut frame = serde_json::from_str::<Envelope>(raw).unwrap_or_else(|_| {
        if let Ok(Value::Object(obj)) = serde_json::from_str::<Value>(raw) {
            let string = |k: &str| match obj.get(k) {
                None | Some(Value::Null | Value::Bool(false)) => String::new(),
                Some(Value::String(s)) => s.clone(),
                Some(v) => v.to_string(),
            };
            Envelope {
                sender: string("sender"),
                exclude: string("exclude"),
                line: string("line"),
                message_id: string("message_id"),
                reliable: obj.get("reliable").is_some_and(|v| match v {
                    Value::Null => false,
                    Value::Bool(b) => *b,
                    Value::String(s) => !s.is_empty(),
                    Value::Array(a) => !a.is_empty(),
                    Value::Object(o) => !o.is_empty(),
                    Value::Number(n) => n.as_f64() != Some(0.),
                }),
            }
        } else {
            Envelope {
                line: raw.into(),
                ..Default::default()
            }
        }
    });
    frame
        .line
        .truncate(frame.line.trim_end_matches(['\r', '\n']).len());
    frame
}

#[derive(serde::Deserialize)]
pub(crate) struct PetUpdate {
    pub character: String,
    pub instance: Option<String>,
    pub drag_id: Option<String>,
    pub w: Option<f64>,
    pub h: Option<f64>,
    pub event: Option<String>,
}

impl PetUpdate {
    pub fn stream(self, topic: &str, sender: &str) -> Option<(u8, String, String)> {
        if self.character.trim().is_empty() || self.instance.as_deref().is_some_and(|s| s != sender)
        {
            return None;
        }
        match topic {
            "PEER_POS" => Some((1, sender.to_owned(), self.character)),
            "PEER_DRAG" => self
                .drag_id
                .filter(|s| !s.is_empty())
                .map(|d| (2, sender.to_owned(), d)),
            _ => None,
        }
    }

    pub fn matches(&self, sender: &str, character: &str) -> bool {
        self.character == character && self.instance.as_deref().is_none_or(|id| id == sender)
    }
}

/// Batch compatibility helper for existing queue users without a registry.
/// Preserve opaque lines and malformed payloads for their original consumer.
pub fn coalesce_latest_peer_positions(mut raw: Vec<String>) -> Vec<String> {
    let mut seen = std::collections::HashSet::new();
    raw.reverse();
    raw.retain(|s| {
        let frame = decode_legacy(s);
        let (topic, data) = split(&frame.line);
        !matches!(topic, "PEER_POS" | "PEER_DRAG")
            || serde_json::from_str::<PetUpdate>(data)
                .ok()
                .and_then(|v| v.stream(topic, &frame.sender))
                .is_none_or(|k| seen.insert(k))
    });
    raw.reverse();
    raw
}

pub(crate) fn split(line: &str) -> (&str, &str) {
    line.split_once('\t').unwrap_or((line, ""))
}
