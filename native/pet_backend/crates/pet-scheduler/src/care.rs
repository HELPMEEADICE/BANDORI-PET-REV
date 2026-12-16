use crate::in_window;

pub const STATES: [&str; 9] = [
    "gaming", "media", "coding", "writing", "chatting", "web", "desktop", "idle", "unknown",
];

pub fn normalize_rule(state: &str, mode: &str, multiplier: Option<f64>) -> (&'static str, f64) {
    let (default_mode, scale) = match state {
        "coding" | "writing" => ("quiet", 2.0),
        "idle" => ("encourage", 0.7),
        _ => ("normal", 1.0),
    };
    let mode = match mode {
        "normal" => "normal",
        "quiet" => "quiet",
        "silent" => "silent",
        "encourage" => "encourage",
        _ => default_mode,
    };
    // Preserve Python's min(4.0, nan) behavior for imported settings.
    let value = multiplier.unwrap_or(scale);
    (
        mode,
        if value.is_nan() {
            4.0
        } else {
            value.clamp(0.25, 4.0)
        },
    )
}

pub struct Care<'a> {
    pub enabled: bool,
    pub base: u16,
    pub quiet: Option<(u16, u16)>,
    pub mode: &'a str,
    pub multiplier: f64,
    pub screen: bool,
    pub lifestyle: bool,
}

pub struct Decision {
    pub reason: String,
    pub delay: Option<u16>,
    pub tone: &'static str,
}

impl Care<'_> {
    fn cooldown(&self) -> u16 {
        (f64::from(self.base) * self.multiplier)
            .round_ties_even()
            .max(1.0) as u16
    }

    // Minute offset from the start of the current day. The end minute is inclusive.
    fn resume(&self, minute: u16) -> Option<u32> {
        let (start, end) = self.quiet?;
        in_window(minute, start, end)
            .then(|| u32::from(end) + 1 + if minute > end { 1440 } else { 0 })
    }

    pub fn screen_ready(&self, minute: u16, anchor: i64, last: Option<i64>) -> i64 {
        const MINUTE: i64 = 60_000_000;
        let mut ready = anchor.saturating_add(i64::from(self.base) * MINUTE);
        if self.enabled {
            if let Some(previous) = last {
                ready = ready.max(previous.saturating_add(i64::from(self.cooldown()) * MINUTE));
            }
            if let Some(resume) = self.resume(minute) {
                ready = ready.max(i64::from(resume) * MINUTE);
            }
        }
        ready
    }

    pub fn evaluate(
        &self,
        minute: u16,
        state: &str,
        kind: &str,
        subkind: &str,
        bypass: bool,
        elapsed: Option<f64>,
    ) -> Decision {
        let allow = |tone| Decision {
            reason: String::new(),
            delay: None,
            tone,
        };
        if !self.enabled {
            return allow("disabled");
        }
        let delay = self.cooldown();
        let block = |reason: String| Decision {
            reason,
            delay: Some(delay),
            tone: "",
        };
        if self.resume(minute).is_some() {
            return Decision {
                tone: "quiet_hours",
                ..block("quiet_hours".into())
            };
        }
        let companion = kind == "proactive_companion";
        let important = companion && matches!(subkind, "bedtime" | "sedentary");
        if kind == "screen_awareness" && !self.screen {
            return block(format!("{state}_blocks_screen_awareness"));
        }
        if companion && !self.lifestyle && !important {
            return block(format!("{state}_blocks_lifestyle"));
        }
        if self.mode == "silent" && !important {
            return block(format!("{state}_silent"));
        }
        if let Some(minutes) = elapsed.filter(|_| !bypass) {
            let left = f64::from(delay) - minutes.max(0.0);
            if left > 0.0 {
                return Decision {
                    delay: Some(left.round_ties_even().max(1.0) as u16),
                    ..block("cooldown".into())
                };
            }
        }
        allow(match self.mode {
            "quiet" => "quiet",
            "silent" => "silent",
            "encourage" => "encourage",
            _ => "normal",
        })
    }
}

pub fn mark<'a>(
    last: &'a str,
    screen: &'a str,
    now: &'a str,
    kind: &str,
    skip: &str,
) -> (&'a str, &'a str, String) {
    if !skip.is_empty() {
        return (last, screen, skip.chars().take(160).collect());
    }
    (
        now,
        if kind == "screen_awareness" {
            now
        } else {
            screen
        },
        String::new(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn closing_minute_and_half_even() {
        let care = Care {
            enabled: true,
            base: 5,
            quiet: Some((1380, 480)),
            mode: "silent",
            multiplier: 0.5,
            screen: true,
            lifestyle: false,
        };
        assert_eq!(care.screen_ready(1400, 0, None), 1921 * 60_000_000);
        assert_eq!(care.screen_ready(480, 0, None), 481 * 60_000_000);
        assert_eq!(
            care.evaluate(
                481,
                "web",
                "proactive_companion",
                "bedtime",
                false,
                Some(0.0)
            )
            .delay,
            Some(2)
        );
        assert_eq!(
            care.evaluate(
                481,
                "web",
                "proactive_companion",
                "bedtime",
                true,
                Some(0.0)
            )
            .tone,
            "silent"
        );
    }
}
