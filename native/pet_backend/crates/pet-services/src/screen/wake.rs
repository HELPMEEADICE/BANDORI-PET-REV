//! Detect suspend or clock jumps at existing scheduler and authorization
//! checkpoints. A tray-less host has no window for OS resume broadcasts.
use std::time::{Duration, SystemTime};
use tokio::time::Instant;

const TOLERANCE: Duration = Duration::from_secs(2);

#[derive(Clone, Copy)]
pub(super) struct Sample {
    instant: Instant,
    wall: SystemTime,
    awake: Option<Duration>,
}

impl Sample {
    #[cfg(test)]
    pub(super) fn after_sleep(seconds: u64) -> Self {
        let mut now = Self::current();
        now.wall += Duration::from_secs(seconds);
        now
    }

    pub fn current() -> Self {
        Self {
            instant: Instant::now(),
            wall: SystemTime::now(),
            awake: uptime(),
        }
    }

    pub fn interrupted(self, now: Self, timer: Option<Duration>) -> bool {
        let elapsed = now.instant.saturating_duration_since(self.instant);
        if timer.is_some_and(|delay| elapsed > delay + TOLERANCE) {
            // This also catches processes frozen by the OS when both clocks
            // include the pause. A delayed automatic capture is expendable.
            return true;
        }
        let awake = self
            .awake
            .zip(now.awake)
            .and_then(|(start, end)| end.checked_sub(start))
            .unwrap_or(elapsed);
        match now.wall.duration_since(self.wall) {
            Ok(wall) => wall.abs_diff(awake) > TOLERANCE,
            Err(error) => error.duration().saturating_add(awake) > TOLERANCE,
        }
    }
}

#[cfg(windows)]
fn uptime() -> Option<Duration> {
    use windows::Win32::System::WindowsProgramming::QueryUnbiasedInterruptTime;
    let mut ticks = 0u64;
    // SAFETY: this synchronous query writes to a single writable u64. It
    // returns 100-ns units of system activity, excluding sleep and hibernation.
    unsafe { QueryUnbiasedInterruptTime(&mut ticks) }
        .as_bool()
        .then(|| Duration::from_micros(ticks / 10))
}

#[cfg(not(windows))]
fn uptime() -> Option<Duration> {
    // Compare wall time with the platform monotonic clock, with the
    // scheduler's requested delay as an independent conservative bound.
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn elapsed_and_active_clocks_detect_both_suspend_conventions_and_wall_steps() {
        let then = Sample {
            awake: Some(Duration::from_secs(500)),
            ..Sample::current()
        };
        let step = |elapsed, wall, awake: u64| Sample {
            instant: then.instant + Duration::from_secs(elapsed),
            wall: then.wall + Duration::from_secs(wall),
            awake: Some(Duration::from_secs(500 + awake)),
        };
        let timer = Some(Duration::from_secs(30));
        assert!(!then.interrupted(step(30, 30, 30), timer));
        assert!(!then.interrupted(step(31, 32, 31), timer));
        assert!(then.interrupted(step(30, 600, 30), timer));
        assert!(then.interrupted(step(600, 600, 600), timer));
        assert!(then.interrupted(step(15, 15, 5), None));
        assert!(then.interrupted(
            Sample {
                wall: then.wall - Duration::from_secs(10),
                ..then
            },
            timer
        ));
        let portable = Sample {
            awake: None,
            ..then
        };
        assert!(portable.interrupted(step(4, 64, 4), None));
        assert!(!portable.interrupted(step(30, 30, 30), timer));
    }
}
