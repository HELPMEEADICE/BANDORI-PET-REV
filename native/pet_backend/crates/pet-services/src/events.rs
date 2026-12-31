//! Daily birthday and festival checks use local civil dates, including after
//! suspend. A broken list is retried without replaying the other list.

use crate::context::{read_json, text, Context};
use chrono::{Datelike, Local, NaiveDate, Timelike};
use serde_json::Value;
use std::time::Duration;

#[derive(Clone, Copy)]
enum Calendar {
    Birthdays,
    Festivals,
}

impl Calendar {
    fn filename(self) -> &'static str {
        match self {
            Self::Birthdays => "birthday_db.json",
            Self::Festivals => "festival_db.json",
        }
    }

    fn messages(self, source: &Value, date: NaiveDate) -> Vec<(String, String)> {
        let mut rows = Vec::new();
        let mut add = |item: &Value| {
            let month = u32::try_from(item["month"].as_u64().unwrap_or_default()).unwrap_or(0);
            let day = u32::try_from(item["day"].as_u64().unwrap_or_default()).unwrap_or(0);
            let birthday = matches!(self, Self::Birthdays);
            let days = if birthday {
                1
            } else {
                item["duration_days"].as_i64().unwrap_or(1)
            };
            if !(1..=366).contains(&days)
                || ![date.year(), date.year() - 1].into_iter().any(|year| {
                    NaiveDate::from_ymd_opt(year, month, day).is_some_and(|start| {
                        (0..days).contains(&date.signed_duration_since(start).num_days())
                    })
                })
            {
                return;
            }
            let label = text(&item["name_zh"]);
            if label.is_empty() {
                return;
            }
            let (title, template) = if birthday {
                (
                    format!("{label}的生日"),
                    "今天是{name_zh}！你可以祝福她生日快乐，或者讨论她的故事。",
                )
            } else {
                (label.to_owned(), text(&item["prompt_template"]))
            };
            let body = template
                .replace("{name_zh}", &title)
                .replace("{month}", &month.to_string())
                .replace("{day}", &day.to_string());
            rows.push((format!("🎉 {title}"), body));
        };
        match self {
            Self::Birthdays => {
                for group in source["birthdays"]
                    .as_object()
                    .into_iter()
                    .flat_map(|m| m.values())
                {
                    if let Some(people) = group.as_object() {
                        people.values().for_each(&mut add);
                    }
                }
            }
            Self::Festivals => {
                if let Some(events) = source["festivals"].as_object() {
                    events.values().for_each(&mut add);
                }
            }
        }
        rows
    }
}

pub(crate) async fn run(ctx: Context) {
    let mut checked = [None; 2];
    let mut errors = [None; 2];
    loop {
        let date = Local::now().date_naive();
        for (i, calendar) in [Calendar::Birthdays, Calendar::Festivals]
            .into_iter()
            .enumerate()
        {
            if checked[i] == Some(date) {
                continue;
            }
            if i == 0 && ctx.cfg()["birthday_tray_notifications_enabled"] == false {
                checked[i] = Some(date);
                continue;
            }
            let path = ctx.assets.join("events").join(calendar.filename());
            let rows = tokio::task::spawn_blocking(move || {
                read_json(&path).map(|source| calendar.messages(&source, date))
            })
            .await;
            match rows {
                Ok(Ok(messages)) => {
                    checked[i] = Some(date);
                    errors[i] = None;
                    for (title, message) in messages {
                        if !ctx.notify(title, message).await {
                            tracing::warn!("calendar notification was not submitted");
                        }
                    }
                }
                _ => {
                    if errors[i].is_none_or(|last: std::time::Instant| {
                        last.elapsed() >= Duration::from_secs(600)
                    }) {
                        tracing::warn!(
                            file = calendar.filename(),
                            "could not read calendar; retrying in 60 seconds"
                        );
                        errors[i] = Some(std::time::Instant::now());
                    }
                }
            }
        }
        let now = Local::now();
        let delay = if date != now.date_naive() {
            1
        } else if checked.contains(&None) || errors.iter().any(Option::is_some) {
            60
        } else {
            (86_400 - now.num_seconds_from_midnight()).min(3600)
        };
        tokio::time::sleep(Duration::from_secs(delay.into())).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn birthday_and_year_boundary() {
        let day = NaiveDate::from_ymd_opt(2027, 1, 1).unwrap();
        let events = json!({
            "birthdays":{"test":{"a":{"name_zh":"甲","month":1,"day":1},
                                 "b":{"name_zh":"乙","month":1,"day":2}}},
            "festivals":{
                "a":{"name_zh":"跨年","month":12,"day":31,"duration_days":2,"prompt_template":"{name_zh} {month}.{day}"},
                "b":{"name_zh":"无效","month":13,"day":1}
            }
        });
        let result = Calendar::Birthdays.messages(&events, day);
        assert_eq!(result.len(), 1);
        assert_eq!(result[0].0, "🎉 甲的生日");
        assert_eq!(
            Calendar::Festivals.messages(&events, day)[0].1,
            "跨年 12.31"
        );
        assert!(Calendar::Festivals
            .messages(&events, day.succ_opt().unwrap())
            .is_empty());
    }
}
