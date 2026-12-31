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

#[derive(Default)]
struct Daily {
    checked: Option<NaiveDate>,
    warned: Option<std::time::Instant>,
}
impl Daily {
    fn failed(&mut self, now: std::time::Instant) -> bool {
        if self
            .warned
            .is_some_and(|last| now.saturating_duration_since(last) < Duration::from_secs(600))
        {
            return false;
        }
        self.warned = Some(now);
        true
    }
    fn done(&mut self, date: NaiveDate) {
        self.checked = Some(date);
        self.warned = None;
    }
    async fn check(&mut self, ctx: &Context, date: NaiveDate, calendar: Calendar) {
        if self.checked == Some(date)
            || ctx.stopped()
            || ctx.facts.borrow()["notification_available"] != true
        {
            return;
        }
        if matches!(calendar, Calendar::Birthdays)
            && ctx.cfg()["birthday_tray_notifications_enabled"] == false
        {
            self.done(date);
            return;
        }
        let path = ctx.assets.join("events").join(calendar.filename());
        let rows = tokio::task::spawn_blocking(move || {
            read_json(&path).map(|source| calendar.messages(&source, date))
        })
        .await;
        if let Ok(Ok(messages)) = rows {
            if ctx.facts.borrow()["notification_available"] != true {
                return;
            }
            self.done(date);
            for (title, message) in messages {
                if matches!(calendar, Calendar::Birthdays)
                    && ctx.cfg()["birthday_tray_notifications_enabled"] == false
                {
                    break;
                }
                if !ctx.notify(title, message).await {
                    tracing::warn!("calendar notification was not submitted");
                }
            }
        } else if self.failed(std::time::Instant::now()) {
            tracing::warn!(
                file = calendar.filename(),
                "could not read calendar; retrying in 60 seconds"
            );
        }
    }
}

fn delay(calendars: &[Daily], date: NaiveDate, now: chrono::DateTime<Local>) -> Duration {
    let seconds = if date != now.date_naive() {
        1
    } else if calendars
        .iter()
        .any(|calendar| calendar.checked != Some(date))
    {
        60
    } else {
        (86_400 - now.num_seconds_from_midnight()).min(3600)
    };
    Duration::from_secs(seconds.into())
}

pub(crate) async fn run(ctx: Context, mut resume: tokio::sync::watch::Receiver<u64>) {
    // Keep the previous startup delay so notification setup and the first
    // renderer get priority. A wake from sleep may have crossed midnight.
    tokio::time::sleep(Duration::from_millis(1150)).await;
    let mut calendars = [Daily::default(), Daily::default()];
    let mut facts = ctx.facts.clone();
    loop {
        // An explicitly tray-less host has no channel for these events.
        // Wait for a real notification sink before reading the calendar,
        // without marking the day checked or arming any periodic wakeup.
        if facts
            .wait_for(|state| state["notification_available"] == true)
            .await
            .is_err()
        {
            return;
        }
        let date = Local::now().date_naive();
        calendars[0].check(&ctx, date, Calendar::Birthdays).await;
        calendars[1].check(&ctx, date, Calendar::Festivals).await;
        tokio::select! {
            _=tokio::time::sleep(delay(&calendars,date,Local::now()))=>(),
            result=resume.changed()=>if result.is_err(){return;},
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{test_support::Host, Event};
    use serde_json::json;

    #[test]
    fn repeated_calendar_failure_rate_limits_logs_and_success_resets_throttle() {
        let date = Local::now().date_naive();
        let started = std::time::Instant::now();
        let mut daily = Daily::default();
        assert!(daily.failed(started));
        assert!(!daily.failed(started + Duration::from_secs(20)));
        assert!(!daily.failed(started + Duration::from_secs(599)));
        assert!(daily.failed(started + Duration::from_secs(600)));
        assert_eq!(daily.checked, None);
        daily.done(date);
        assert_eq!(daily.checked, Some(date));
        assert_eq!(daily.warned, None);
        assert!(daily.failed(started + Duration::from_secs(605)));
    }

    #[tokio::test]
    async fn no_tray_defers_calendar_reads_until_notifications_are_available() {
        use tokio::{sync::watch, time::timeout};
        let mut host = Host::new(
            json!({"birthday_tray_notifications_enabled":false}),
            json!({"notification_available":false}),
        );
        let mut state = Daily::default();
        state
            .check(&host.ctx, Local::now().date_naive(), Calendar::Festivals)
            .await;
        assert!(state.checked.is_none() && state.warned.is_none());
        let events = host.ctx.assets.join("events");
        std::fs::create_dir(&events).unwrap();
        std::fs::write(
            events.join("festival_db.json"),
            json!({"festivals":{"all":{
                "month":1,"day":1,"duration_days":366,"name_zh":"合成节日"
            }}})
            .to_string(),
        )
        .unwrap();
        let (sender, resume) = watch::channel(0);
        let task = tokio::spawn(run(host.ctx.clone(), resume));
        assert!(timeout(Duration::from_millis(1300), host.events.recv())
            .await
            .is_err());
        host.facts
            .send_replace(std::sync::Arc::new(json!({"notification_available":true})));
        let Event::Notify { title, reply, .. } = host.event().await else {
            panic!("missing deferred festival");
        };
        assert_eq!(title, "🎉 合成节日");
        reply.send(true).unwrap();
        sender.send_replace(1);
        assert!(timeout(Duration::from_millis(100), host.events.recv())
            .await
            .is_err());
        drop(sender);
        timeout(Duration::from_secs(2), task)
            .await
            .unwrap()
            .unwrap();
    }

    #[tokio::test]
    async fn birthday_opt_out_and_bad_calendar_retries_do_not_repeat_other_notifications() {
        let mut host = Host::new(
            json!({"birthday_tray_notifications_enabled":false}),
            json!({"notification_available":true}),
        );
        let ctx = host.ctx.clone();
        let dir = ctx.assets.join("events");
        std::fs::create_dir(&dir).unwrap();
        let now = Local::now();
        let date = now.date_naive();
        let next = date.succ_opt().unwrap();
        let item =
            |d: NaiveDate, name: &str| json!({"month":d.month(),"day":d.day(),"name_zh":name});
        std::fs::write(
            dir.join("birthday_db.json"),
            json!({"birthdays":{"one":{
                "a":item(date,"甲"),"b":item(next,"乙")
            }}})
            .to_string(),
        )
        .unwrap();
        let calendar = dir.join("festival_db.json");
        std::fs::write(&calendar, "{").unwrap();
        let mut states = [Daily::default(), Daily::default()];
        states[0].check(&ctx, date, Calendar::Birthdays).await;
        states[1].check(&ctx, date, Calendar::Festivals).await;
        assert_eq!(states[0].checked, Some(date));
        assert!(host.events.try_recv().is_err());
        assert!(states[1].warned.is_some());
        assert_eq!(delay(&states, date, now), Duration::from_secs(60));
        std::fs::write(
            &calendar,
            json!({"festivals":{"today":item(date,"节日")}}).to_string(),
        )
        .unwrap();
        let ((), ()) = tokio::join!(states[1].check(&ctx, date, Calendar::Festivals), async {
            let Event::Notify { title, reply, .. } = host.event().await else {
                panic!("missing festival")
            };
            assert_eq!(title, "🎉 节日");
            reply.send(true).unwrap();
        });
        states[1].check(&ctx, date, Calendar::Festivals).await;
        assert_eq!(states[1].checked, Some(date));
        assert!(states[1].warned.is_none());
        assert_eq!(
            delay(&states, date, now),
            Duration::from_secs((86_400 - now.num_seconds_from_midnight()).min(3600).into())
        );
        assert!(host.events.try_recv().is_err());
        host.settings.send_modify(|cfg| {
            std::sync::Arc::make_mut(cfg)["birthday_tray_notifications_enabled"] = json!(true)
        });
        let ((), ()) = tokio::join!(states[0].check(&ctx, next, Calendar::Birthdays), async {
            let Event::Notify {
                title, text, reply, ..
            } = host.event().await
            else {
                panic!("missing birthday")
            };
            assert_eq!(title, "🎉 乙的生日");
            assert!(text.contains("乙的生日"));
            reply.send(true).unwrap();
        });
    }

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
