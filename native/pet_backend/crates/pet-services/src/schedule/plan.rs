use super::{
    calendar::{days, next_alarm, next_proactive, parse, stamp, Clock},
    normalize, selected,
};
use crate::{
    care,
    context::{number, text, Context},
};
use chrono::Duration;
use serde_json::{json, Value};

const MAX_BATCH: usize = 32;

#[derive(Debug)]
pub(super) struct Plan {
    pub updates: Value,
    pub due: Vec<Value>,
    pub next: Option<Clock>,
}

impl Plan {
    fn scheduled(&mut self, next: Option<Clock>) {
        if let Some(when) = next {
            self.next = Some(self.next.map_or(when, |other| when.min(other)));
        }
    }
    fn take(&mut self, item: &Value, now: Clock) -> bool {
        let Some(next) = parse(&item["next_at"]) else {
            return false;
        };
        if next > now || self.due.len() >= MAX_BATCH {
            self.scheduled(Some(next));
            return false;
        }
        true
    }
    fn update(&mut self, before: &Value, key: &str, after: Value) {
        if before[key] != after {
            self.updates[key] = after;
        }
    }
}

fn repeat_label(ctx: &Context, days: &[u8]) -> String {
    match days {
        [] => ctx.tr("ReminderCore.repeat_no_repeat", "不重复"),
        [0, 1, 2, 3, 4, 5, 6] => ctx.tr("ReminderCore.repeat_daily", "每天"),
        [0, 1, 2, 3, 4] => ctx.tr("ReminderCore.repeat_weekdays", "工作日"),
        [5, 6] => ctx.tr("ReminderCore.repeat_weekends", "周末"),
        _ => {
            let names = [
                ("mon", "周一"),
                ("tue", "周二"),
                ("wed", "周三"),
                ("thu", "周四"),
                ("fri", "周五"),
                ("sat", "周六"),
                ("sun", "周日"),
            ];
            days.iter()
                .filter_map(|&i| names.get(usize::from(i)))
                .map(|(id, label)| ctx.tr(&format!("ReminderCore.weekday_{id}"), label))
                .collect::<Vec<_>>()
                .join(&ctx.tr("ReminderCore.weekday_separator", "、"))
        }
    }
}

fn alarm(ctx: &Context, cfg: &Value, now: Clock, alarm: &mut Value) -> Value {
    let repeat = days(&alarm["repeat_days"]);
    let title = ctx.tr("Reminder.title_alarm", "闹钟提醒");
    let message = json!({
        "kind":"alarm","title":title,"notification_title":title,
        "character":selected(cfg,text(&alarm["character"])),
        "description":alarm["description"],"time":alarm["time"],
        "scheduled_at":alarm["next_at"],"triggered_at":stamp(now),
        "repeat_label":repeat_label(ctx,&repeat)
    });
    alarm["last_triggered_at"] = json!(stamp(now));
    if repeat.is_empty() {
        alarm["enabled"] = json!(false);
        alarm["next_at"] = json!("");
    } else {
        let next = super::calendar::clock(text(&alarm["time"]))
            .and_then(|time| next_alarm(time, &repeat, now + Duration::seconds(30)));
        alarm["next_at"] = json!(next.map(stamp).unwrap_or_default());
    }
    message
}

fn cycle(ctx: &Context, cfg: &Value, now: Clock, item: &mut Value) -> Value {
    let repeats = number(&item["repeat_count"], 1).clamp(1, 24) as u8;
    let completed = number(&item["completed_focus_count"], 0).clamp(0, repeats.into()) as u8;
    let (phase, count) = pet_scheduler::advance(item["phase"] == "focus", completed, repeats);
    let (kind, duration, label) = match phase {
        "short_break" => ("pomodoro_break", 300, "番茄钟休息"),
        "long_break" => ("pomodoro_break", 900, "番茄钟休息"),
        "focus" => ("pomodoro_focus", 1500, "番茄钟专注"),
        _ => ("pomodoro_done", 0, "番茄钟完成"),
    };
    let mut message = json!({
        "kind":kind,"title":ctx.tr(&format!("Reminder.title_{kind}"),label),
        "notification_title":ctx.tr("Reminder.notification_pomodoro","番茄钟提醒"),
        "character":selected(cfg,text(&item["character"])),"description":item["description"],
        "completed":count,"repeat_count":repeats,"triggered_at":stamp(now),
    });
    if phase == "completed" {
        item["status"] = json!("completed");
        item["next_at"] = json!("");
    } else {
        message["phase"] = json!(phase);
        if phase != "focus" {
            message["is_final_break"] = json!(count >= u16::from(repeats));
        }
        item["next_at"] = json!(stamp(now + Duration::seconds(duration)));
    }
    item["phase"] = json!(phase);
    item["phase_duration_sec"] = json!(duration);
    item["completed_focus_count"] = json!(count);
    item["updated_at"] = json!(stamp(now));
    item["phase_started_at"] = json!(stamp(now));
    message
}

fn proactive(ctx: &Context, cfg: &Value, now: Clock, initial: bool, plan: &mut Plan) {
    if !cfg["proactive_companion"].is_object() {
        return;
    }
    let mut settings = normalize::proactive(&cfg["proactive_companion"], now, initial);
    if settings["enabled"] != true {
        return;
    }
    let character = text(&settings["character"]).to_owned();
    let mut policy = cfg["proactive_care_policy"].clone();
    let mut state = None;
    for item in settings["items"].as_array_mut().into_iter().flatten() {
        if item["enabled"] != true || !plan.take(item, now) {
            continue;
        }
        let state = state.get_or_insert_with(crate::desktop::state);
        let kind = text(&item["kind"]);
        let decision = care::decision(
            &policy,
            care::base(cfg),
            state.category,
            now,
            Some(kind),
            false,
        );
        let reason = text(&decision["reason"]);
        care::mark(&mut policy, now, false, reason);
        if decision["allow"] == true {
            let configured = text(&item["character"]);
            let role = selected(
                cfg,
                if configured.is_empty() {
                    &character
                } else {
                    configured
                },
            );
            let message = json!({
                "kind":"proactive_companion","proactive_kind":kind,
                "title":ctx.tr(&format!("Reminder.proactive_{kind}_title"),text(&item["title"])),
                "description":ctx.tr(&format!("Reminder.proactive_{kind}_description"),text(&item["description"])),
                "notification_title":ctx.tr("Reminder.title_proactive","生活节奏提醒"),
                "character":role,"scheduled_at":item["next_at"],"triggered_at":stamp(now),
                "schedule_type":item["schedule_type"],"interval_minutes":number(&item["interval_minutes"],0),
                "active_start":text(&item["active_start"]),"active_end":text(&item["active_end"]),
                "care_policy":decision
            });
            plan.due.push(message);
            item["last_triggered_at"] = json!(stamp(now));
        }
        let delay = number(&decision["next_delay_minutes"], 0);
        let next = if delay > 0 {
            Some(now + Duration::minutes(delay))
        } else {
            next_proactive(item, now + Duration::seconds(30))
        };
        item["next_at"] = json!(next.map(stamp).unwrap_or_default());
        plan.scheduled(next);
    }
    plan.update(cfg, "proactive_companion", settings);
    plan.update(cfg, "proactive_care_policy", policy);
}

pub(super) fn make(ctx: &Context, cfg: &Value, now: Clock, initial: bool) -> Plan {
    let mut plan = Plan {
        updates: json!({}),
        due: Vec::new(),
        next: None,
    };
    for (key, is_alarm) in [("alarms", true), ("pomodoros", false)] {
        if !cfg[key].is_array() {
            continue;
        }
        let mut items = normalize::rows(&cfg[key], now, is_alarm);
        for item in &mut items {
            if !(if is_alarm {
                item["enabled"] == true
            } else {
                item["status"] == "running"
            }) || !plan.take(item, now)
            {
                continue;
            }
            let message = if is_alarm {
                alarm(ctx, cfg, now, item)
            } else {
                cycle(ctx, cfg, now, item)
            };
            plan.due.push(message);
            plan.scheduled(parse(&item["next_at"]));
        }
        plan.update(cfg, key, Value::Array(items));
    }
    proactive(ctx, cfg, now, initial, &mut plan);
    plan
}
