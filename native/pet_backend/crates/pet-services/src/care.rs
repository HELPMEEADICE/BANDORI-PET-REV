//! Configuration projection for pet_scheduler::care. Quiet hours and scene
//! exclusions also apply to a manual test. Only cooldown may be bypassed.
use crate::{
    context::{number, text},
    schedule::calendar::{bool_or, clock, minutes, parse, stamp, Clock},
};
use pet_scheduler::care::{self, Care};
use serde_json::{json, Value};

pub(crate) fn base(cfg: &Value) -> u16 {
    let raw = &cfg["proactive_care_policy"];
    let default = number(&cfg["screen_awareness_interval_minutes"], 30);
    number(&raw["global_cooldown_minutes"], default).clamp(5, 120) as u16
}

fn rule(policy: &Value, state: &str, base: u16) -> Care<'static> {
    let entry = &policy["state_rules"][state];
    let scale = entry["cooldown_multiplier"]
        .as_f64()
        .or_else(|| text(&entry["cooldown_multiplier"]).parse().ok());
    let (mode, multiplier) =
        care::normalize_rule(state, &text(&entry["mode"]).to_lowercase(), scale);
    Care {
        enabled: bool_or(&policy["enabled"], true),
        base,
        quiet: bool_or(&policy["quiet_hours_enabled"], false).then(|| {
            (
                clock(text(&policy["quiet_start"]))
                    .map(minutes)
                    .unwrap_or(23 * 60 + 30),
                clock(text(&policy["quiet_end"]))
                    .map(minutes)
                    .unwrap_or(8 * 60),
            )
        }),
        mode,
        multiplier,
        screen: bool_or(&entry["allow_screen_awareness"], true),
        lifestyle: bool_or(&entry["allow_lifestyle_reminders"], true),
    }
}

pub(crate) fn decision(
    policy: &Value,
    base: u16,
    state: &str,
    now: Clock,
    subkind: Option<&str>,
    manual: bool,
) -> Value {
    let last = parse(&policy["last_care_at"]).map(|last| (now - last).num_seconds() as f64 / 60.);
    let kind = if subkind.is_some() {
        "proactive_companion"
    } else {
        "screen_awareness"
    };
    let d = rule(policy, state, base).evaluate(
        minutes(now),
        state,
        kind,
        subkind.unwrap_or(""),
        manual,
        last,
    );
    let tone = match d.tone {
        "quiet" => "用户可能正在专注，语气要轻，不要要求立即回应。",
        "silent" => "只在重要健康或睡前提醒时开口，语气要短。",
        "encourage" => "用户可能空闲或离开过，语气可以更温和主动。",
        "normal" => "自然、简短，像日常关心。",
        "disabled" => "自然、简短，不要解释触发机制。",
        "quiet_hours" => "勿扰时段内保持安静。",
        _ => "",
    };
    json!({"allow":d.reason.is_empty(),"reason":d.reason,"next_delay_minutes":d.delay,"tone_hint":tone})
}

pub(crate) fn screen_ready(cfg: &Value, state: &str, now: Clock, anchor: Clock) -> Clock {
    let policy = &cfg["proactive_care_policy"];
    let midnight = now.date().and_time(chrono::NaiveTime::MIN);
    let offset = |v: Clock| (v - midnight).num_microseconds().unwrap_or(i64::MAX);
    let wait = rule(policy, state, base(cfg)).screen_ready(
        minutes(now),
        offset(anchor),
        parse(&policy["last_care_at"]).map(offset),
    );
    midnight
        .checked_add_signed(chrono::Duration::microseconds(wait))
        .unwrap_or(Clock::MAX)
}

/// Retain editable fields and unknown extensions. The host compares this key
/// against the original snapshot before committing it to disk.
pub(crate) fn mark(policy: &mut Value, now: Clock, screen: bool, reason: &str) {
    if !policy.is_object() {
        *policy = json!({});
    }
    let time = stamp(now);
    let (last, seen, skip) = care::mark(
        text(&policy["last_care_at"]),
        text(&policy["last_screen_awareness_at"]),
        &time,
        if screen {
            "screen_awareness"
        } else {
            "proactive_companion"
        },
        reason,
    );
    let last = last.to_owned();
    let seen = seen.to_owned();
    policy["last_care_at"] = json!(last);
    policy["last_screen_awareness_at"] = json!(seen);
    policy["last_skip_reason"] = json!(skip);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn quiet_cooldown_and_scene_are_independent() {
        let mut policy = json!({"quiet_hours_enabled":true,"last_care_at":"2027-01-01T07:59:00",
            "state_rules":{"coding":{"allow_screen_awareness":false}}});
        let now = parse(&json!("2027-01-01T08:00:59")).unwrap();
        let later = now + chrono::Duration::minutes(1);
        assert_eq!(
            decision(&policy, 30, "coding", now, None, true)["reason"],
            "quiet_hours"
        );
        assert_eq!(
            decision(&policy, 30, "coding", later, None, true)["reason"],
            "coding_blocks_screen_awareness"
        );
        assert_eq!(
            decision(&policy, 30, "idle", later, None, false)["reason"],
            "cooldown"
        );
        assert_eq!(
            decision(&policy, 30, "idle", later, None, true)["allow"],
            true
        );
        mark(&mut policy, now, true, "cancelled");
        assert_eq!(policy["last_care_at"], "2027-01-01T07:59:00");
        mark(&mut policy, later, true, "");
        assert_eq!(policy["last_care_at"], stamp(later));
        assert_eq!(policy["last_screen_awareness_at"], stamp(later));
        assert_eq!(policy["last_skip_reason"], "");
    }

    #[test]
    fn quiet_hours_and_manual_bypass_across_states() {
        let now = parse(&json!("2026-06-09T23:59:45")).unwrap();
        let mut policy = json!({"global_cooldown_minutes":35, "state_rules":{
            "gaming":{"mode":"silent", "allow_lifestyle_reminders":false},
            "web":{"allow_screen_awareness":false}
        }});
        mark(&mut policy, now, true, "");
        for quiet in [true, false] {
            policy["quiet_hours_enabled"] = json!(quiet);
            for state in care::STATES {
                for kind in [None, Some("water"), Some("bedtime")] {
                    for manual in [true, false] {
                        let result = decision(&policy, 35, state, now, kind, manual);
                        let blocked = (state == "gaming" && kind != Some("bedtime"))
                            || (state == "web" && kind.is_none());
                        assert_eq!(result["allow"], manual && !quiet && !blocked);
                        if quiet {
                            assert_eq!(result["reason"], "quiet_hours");
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn midnight_and_coding_intervals_respect_the_last_successful_check() {
        use chrono::Duration;
        let now = parse(&json!("2026-01-01T23:59:30")).unwrap();
        let mut cfg = json!({"proactive_care_policy":{"quiet_hours_enabled":true,"global_cooldown_minutes":1}});
        assert_eq!(
            screen_ready(&cfg, "unknown", now, now),
            parse(&json!("2026-01-02T08:01:00")).unwrap()
        );
        cfg["proactive_care_policy"]["enabled"] = json!(false);
        assert_eq!(
            screen_ready(&cfg, "unknown", now, now),
            now + Duration::minutes(5)
        );
        cfg["proactive_care_policy"]["global_cooldown_minutes"] = json!(999);
        assert_eq!(
            screen_ready(&cfg, "unknown", now, now),
            now + Duration::minutes(120)
        );
        let noon = parse(&json!("2026-01-01T12:00:00")).unwrap();
        let later = noon + Duration::minutes(40);
        let mut policy = json!({});
        mark(&mut policy, noon, true, "");
        mark(&mut policy, later, true, &"🙃".repeat(200));
        assert_eq!(policy["last_skip_reason"], "🙃".repeat(160));
        assert_eq!(policy["last_screen_awareness_at"], stamp(noon));
        assert_eq!(
            decision(&policy, 30, "coding", later, Some("water"), false)["reason"],
            "cooldown"
        );
        assert_eq!(
            decision(&policy, 30, "idle", later, Some("water"), false)["allow"],
            true
        );
        cfg["proactive_care_policy"] = policy;
        assert_eq!(
            screen_ready(&cfg, "coding", later, noon),
            noon + Duration::hours(1)
        );
    }
}
