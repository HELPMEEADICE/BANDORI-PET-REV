//! Local wall-clock scheduling. The caller owns the clock and calendar.
const DAY: u32 = 1440;

/// Return a day offset to a strictly future alarm. Monday is day zero.
pub fn alarm_day(
    weekday: u8,
    minute: u16,
    target: u16,
    days: &[u8],
    date_offset: Option<i32>,
) -> Option<i32> {
    let first = i32::from(target <= minute);
    if days.is_empty() {
        return Some(date_offset.unwrap_or(first)).filter(|&n| n >= first);
    }
    (first..first + 7).find(|&n| days.contains(&(((i32::from(weekday) + n) % 7) as u8)))
}

/// Both active and quiet windows include the entire closing minute.
pub fn in_window(now: u16, start: u16, end: u16) -> bool {
    if start <= end {
        (start..=end).contains(&now)
    } else {
        now >= start || now <= end
    }
}

/// Seconds to the next interval tick or the next opening at second zero.
pub fn proactive_delay(minute: u16, second: u8, interval: u16, start: u16, end: u16) -> u32 {
    let current = u32::from(minute);
    let candidate = (current + u32::from(interval)) % DAY;
    if in_window(candidate as u16, start, end) {
        return u32::from(interval) * 60;
    }
    let until_open = (u32::from(start) + DAY - 1 - current % DAY) % DAY + 1;
    until_open * 60 - u32::from(second.min(59))
}

/// The final break is observed before marking a cycle complete.
pub fn advance(focusing: bool, completed: u8, repeats: u8) -> (&'static str, u16) {
    if focusing {
        let count = u16::from(completed) + 1;
        (
            if count % 4 == 0 {
                "long_break"
            } else {
                "short_break"
            },
            count,
        )
    } else {
        (
            if completed >= repeats {
                "completed"
            } else {
                "focus"
            },
            completed.into(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alarm_is_strictly_future() {
        assert_eq!(alarm_day(6, 720, 720, &[6], None), Some(7));
        assert_eq!(alarm_day(6, 720, 719, &[0], None), Some(1));
        assert_eq!(alarm_day(6, 720, 720, &[], Some(0)), None);
        assert_eq!(alarm_day(6, 720, 721, &[], Some(0)), Some(0));
    }
    #[test]
    fn overnight_and_exact_minute() {
        assert_eq!(proactive_delay(1439, 59, 11, 1320, 10), 660);
        assert_eq!(proactive_delay(1439, 59, 12, 1320, 10), 1321 * 60 - 59);
        assert_eq!(proactive_delay(540, 50, 60, 540, 540), 86400 - 50);
        assert_eq!(proactive_delay(500, 45, 120, 540, 600), 40 * 60 - 45);
    }
    #[test]
    fn final_break() {
        assert_eq!(advance(true, 3, 4), ("long_break", 4));
        assert_eq!(advance(false, 4, 4), ("completed", 4));
        assert_eq!(advance(false, 1, 2), ("focus", 1));
    }
}
pub mod care;
