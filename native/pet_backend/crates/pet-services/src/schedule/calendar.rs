//! Wall-clock helpers for the historic local (timezone-free) config format.
//! The existing scheduler owns weekday, overnight window and cycle arithmetic.
use crate::context::{number, text};
use chrono::{Datelike, Local, NaiveDateTime, NaiveTime, Timelike};
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;

pub(crate) type Clock = NaiveDateTime;

pub(crate) fn now() -> Clock {
    let value = Local::now().naive_local();
    value.with_nanosecond(0).unwrap_or(value)
}
pub(crate) fn stamp(value: Clock) -> String {
    value.format("%Y-%m-%dT%H:%M:%S").to_string()
}
pub(crate) fn parse(value: &Value) -> Option<Clock> {
    let s = text(value);
    s.parse::<Clock>()
        .ok()
        .or_else(|| Clock::parse_from_str(s, "%Y-%m-%d %H:%M:%S%.f").ok())
        .or_else(|| {
            chrono::DateTime::parse_from_rfc3339(s)
                .ok()
                .map(|t| t.with_timezone(&Local).naive_local())
        })
}

pub(crate) fn minutes(time: impl Timelike) -> u16 {
    (time.num_seconds_from_midnight() / 60) as u16
}
pub(crate) fn clock(s: &str) -> Option<NaiveTime> {
    static CLOCK: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?:^|[^\d])([01]?[0-9]|2[0-3])[:：点时]([0-5][0-9])?").expect("time pattern")
    });
    static HOUR: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:^|[^\d])([01]?[0-9]|2[0-3])\D*$").expect("hour pattern"));
    let found = CLOCK.captures(s).or_else(|| HOUR.captures(s))?;
    let hour = found.get(1)?.as_str().parse().ok()?;
    let minute = found
        .get(2)
        .and_then(|v| v.as_str().parse().ok())
        .unwrap_or(0);
    NaiveTime::from_hms_opt(hour, minute, 0)
}
pub(crate) fn bool_or(v: &Value, fallback: bool) -> bool {
    if let Some(state) = v.as_bool() {
        return state;
    }
    if let Some(number) = v.as_f64() {
        return number != 0.;
    }
    match text(v).to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "y" | "on" | "enabled" | "enable" | "开" | "开启" | "启用"
        | "是" => true,
        "0" | "false" | "no" | "n" | "off" | "disabled" | "disable" | "关" | "关闭" | "禁用"
        | "否" => false,
        _ => fallback,
    }
}

pub(super) fn days(v: &Value) -> Vec<u8> {
    let mut found = [false; 7];
    let mut add = |key: &str| {
        let index = match key.trim().to_ascii_lowercase().as_str() {
            "mon" | "monday" | "周一" | "星期一" | "0" => 0,
            "tue" | "tuesday" | "周二" | "星期二" | "1" => 1,
            "wed" | "wednesday" | "周三" | "星期三" | "2" => 2,
            "thu" | "thursday" | "周四" | "星期四" | "3" => 3,
            "fri" | "friday" | "周五" | "星期五" | "4" => 4,
            "sat" | "saturday" | "周六" | "星期六" | "5" => 5,
            "sun" | "sunday" | "周日" | "周天" | "星期日" | "星期天" | "6" | "7" => 6,
            _ => return,
        };
        found[index] = true;
    };
    if let Some(items) = v.as_array() {
        for item in items {
            if let Some(key) = item.as_str() {
                add(key);
            } else if item.is_number() {
                add(&item.to_string());
            }
        }
    } else if let Some(s) = v.as_str() {
        match s.trim().to_ascii_lowercase().as_str() {
            "daily" | "everyday" | "每天" | "每日" => return (0..7).collect(),
            "weekdays" | "workdays" | "工作日" => return (0..5).collect(),
            "weekends" | "周末" => return vec![5, 6],
            pattern => pattern
                .split(|c: char| c.is_whitespace() || ",，、".contains(c))
                .for_each(add),
        }
    } else if v.is_number() {
        add(&v.to_string());
    }
    (0..7u8).filter(|&i| found[i as usize]).collect()
}

pub(super) fn next_alarm(time: NaiveTime, weekdays: &[u8], after: Clock) -> Option<Clock> {
    let offset = pet_scheduler::alarm_day(
        after.weekday().num_days_from_monday() as u8,
        minutes(after),
        minutes(time),
        weekdays,
        None,
    )?;
    after
        .date()
        .and_time(time)
        .checked_add_signed(chrono::Duration::days(i64::from(offset)))
}
pub(super) fn next_proactive(item: &Value, after: Clock) -> Option<Clock> {
    if item["schedule_type"] != "interval" {
        return next_alarm(clock(text(&item["time"]))?, &[], after);
    }
    let start = clock(text(&item["active_start"]))
        .map(minutes)
        .unwrap_or(9 * 60);
    let end = clock(text(&item["active_end"]))
        .map(minutes)
        .unwrap_or(22 * 60);
    let interval = number(&item["interval_minutes"], 60).clamp(10, 480) as u16;
    let delay =
        pet_scheduler::proactive_delay(minutes(after), after.second() as u8, interval, start, end);
    after.checked_add_signed(chrono::Duration::seconds(i64::from(delay)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn civil_clock_and_weekdays() {
        let monday = parse(&json!("2027-01-04T09:05:00")).unwrap();
        assert_eq!(clock("上午9点05"), clock("09：05"));
        assert_eq!(clock("25:61"), None);
        let days = days(&json!([0, 6, 0, "星期一", "wednesday", 7, 9]));
        assert_eq!(days, vec![0, 2, 6]);
        assert_eq!(
            stamp(next_alarm(clock("9:05").unwrap(), &days, monday).unwrap()),
            "2027-01-06T09:05:00"
        );
        assert_eq!(
            next_alarm(clock("9:06").unwrap(), &days, monday)
                .unwrap()
                .date(),
            monday.date()
        );
    }
}
