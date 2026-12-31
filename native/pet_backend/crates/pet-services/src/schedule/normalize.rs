use super::calendar::{bool_or, clock, days, next_alarm, next_proactive, parse, stamp, Clock};
use crate::context::{number, text};
use serde_json::{json, Value};
use std::collections::HashSet;
use uuid::Uuid;

fn fallback(row: &mut Value, field: &str, default: impl FnOnce() -> String) {
    if text(&row[field]).is_empty() {
        row[field] = json!(default());
    }
}
fn common(row: &mut Value, kind: &str, now: Clock) {
    fallback(row, "id", || {
        format!("{}_{}", kind, &Uuid::new_v4().simple().to_string()[..12])
    });
    fallback(row, "created_at", || stamp(now));
    row["description"] = json!(text(&row["description"])
        .chars()
        .take(240)
        .collect::<String>());
    let role = text(&row["character"]);
    row["character"] = json!(if role.is_empty() {
        text(&row["role"])
    } else {
        role
    });
}

/// Pause and cancel states survive normalization. One-shot alarms retain the
/// explicitly persisted date instead of being moved to the next day on load.
pub(super) fn rows(raw: &Value, now: Clock, alarm: bool) -> Vec<Value> {
    let mut result = Vec::new();
    let mut ids = HashSet::new();
    for v in raw
        .as_array()
        .into_iter()
        .flatten()
        .filter(|r| r.is_object())
    {
        let mut row = v.clone();
        common(&mut row, if alarm { "alarm" } else { "pomodoro" }, now);
        let mut next = parse(&row["next_at"]);
        if alarm {
            let Some(time) = clock(text(&row["time"])) else {
                continue;
            };
            let repeat = days(row.get("repeat_days").unwrap_or(&row["repeat"]));
            let enabled = bool_or(&row["enabled"], true);
            if enabled && next.is_none() {
                next = next_alarm(time, &repeat, now);
            }
            row["enabled"] = json!(enabled);
            row["time"] = json!(time.format("%H:%M").to_string());
            row["repeat_days"] = json!(repeat);
            fallback(&mut row, "last_triggered_at", String::new);
        } else {
            let repeats = number(&row["repeat_count"], 1).clamp(1, 24);
            let status = text(&row["status"]).to_ascii_lowercase();
            let phase = text(&row["phase"]).to_ascii_lowercase();
            let status = match status.as_str() {
                "paused" | "completed" | "cancelled" => status.as_str(),
                _ => "running",
            };
            let phase = match phase.as_str() {
                "short_break" | "long_break" | "completed" => phase.as_str(),
                _ => "focus",
            };
            let mut duration = number(&row["phase_duration_sec"], 0);
            if duration <= 0 {
                duration = match phase {
                    "focus" => 1500,
                    "long_break" => 900,
                    _ => 300,
                };
            }
            if status == "running" && next.is_none() {
                next = chrono::Duration::try_seconds(duration)
                    .and_then(|dt| now.checked_add_signed(dt));
                if next.is_none() {
                    duration = 1500;
                    next = now.checked_add_signed(chrono::Duration::seconds(duration));
                }
            }
            row["repeat_count"] = json!(repeats);
            row["completed_focus_count"] =
                json!(number(&row["completed_focus_count"], 0).clamp(0, repeats));
            row["status"] = json!(status);
            row["phase"] = json!(phase);
            row["phase_duration_sec"] = json!(if status == "completed" { 0 } else { duration });
            for k in ["phase_started_at", "updated_at"] {
                fallback(&mut row, k, || stamp(now));
            }
        }
        row["next_at"] = json!(next.map(stamp).unwrap_or_default());
        if ids.insert(text(&row["id"]).to_owned()) {
            result.push(row);
        }
    }
    result
}

fn defaults() -> [Value; 5] {
    [
        json!({"id":"morning","title":"早安问候","description":"早上问候用户，轻轻确认今天要做什么。","time":"08:30"}),
        json!({"id":"water","title":"喝水提醒","description":"提醒用户喝水，语气自然一点。","schedule_type":"interval","interval_minutes":90}),
        json!({"id":"sedentary","title":"久坐提醒","description":"提醒用户站起来活动一下，照顾肩颈和眼睛。","schedule_type":"interval","interval_minutes":60}),
        json!({"id":"evening_review","title":"计划复盘","description":"提醒用户简单复盘今天的计划、完成情况和明天要处理的事。","time":"21:30"}),
        json!({"id":"bedtime","title":"睡前提醒","description":"提醒用户差不多该收尾休息了。","time":"23:30"}),
    ]
}

pub(super) fn proactive(raw: &Value, now: Clock, initial: bool) -> Value {
    let mut entries = serde_json::Map::new();
    for preset in defaults() {
        entries.insert(text(&preset["id"]).to_owned(), preset);
    }
    for row in raw["items"].as_array().into_iter().flatten() {
        let id = text(&row["id"]);
        if id.is_empty() || id == "desktop_state" || text(&row["kind"]) == "desktop_state" {
            continue;
        }
        if let Some(fields) = row.as_object() {
            let item = entries.entry(id).or_insert_with(|| json!({}));
            if let Some(map) = item.as_object_mut() {
                map.extend(fields.clone());
            }
        }
    }
    let enabled = bool_or(&raw["enabled"], false);
    for (id, row) in &mut entries {
        row["id"] = json!(id);
        row["enabled"] = json!(bool_or(&row["enabled"], true));
        for key in ["title", "kind"] {
            fallback(row, key, || id.to_owned());
        }
        row["title"] = json!(text(&row["title"]).chars().take(80).collect::<String>());
        row["description"] = json!(text(&row["description"])
            .chars()
            .take(240)
            .collect::<String>());
        for key in ["character", "last_triggered_at"] {
            fallback(row, key, String::new);
        }
        if text(&row["schedule_type"]).eq_ignore_ascii_case("interval") {
            row["schedule_type"] = json!("interval");
            row["interval_minutes"] = json!(number(
                &row["interval_minutes"],
                if id == "water" { 90 } else { 60 }
            )
            .clamp(10, 480));
            for (key, d) in [("active_start", "09:00"), ("active_end", "22:00")] {
                row[key] = json!(clock(text(&row[key]))
                    .map(|t| t.format("%H:%M").to_string())
                    .unwrap_or_else(|| d.into()));
            }
        } else {
            row["schedule_type"] = json!("daily");
            let d = match id.as_str() {
                "bedtime" => "23:30",
                "evening_review" => "21:30",
                _ => "08:30",
            };
            row["time"] = json!(clock(text(&row["time"]))
                .map(|t| t.format("%H:%M").to_string())
                .unwrap_or_else(|| d.into()));
        }
        let mut next = parse(&row["next_at"]);
        if row["enabled"] != true {
            next = None;
        } else if next.is_none() || (initial && enabled && next.is_some_and(|v| v <= now)) {
            next = next_proactive(row, now);
        }
        row["next_at"] = json!(next.map(stamp).unwrap_or_default());
    }
    let mut result = if raw.is_object() {
        raw.clone()
    } else {
        json!({})
    };
    result["enabled"] = json!(enabled);
    result["character"] = json!(text(&raw["character"]));
    result["items"] = Value::Array(entries.into_iter().map(|(_, v)| v).collect());
    result
}
