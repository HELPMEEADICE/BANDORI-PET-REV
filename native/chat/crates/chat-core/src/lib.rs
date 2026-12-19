//! UI-independent rules shared by the two chat hosts.
use serde_json::Value;
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};

pub const PAGE_SIZE: usize = 30;

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Target {
    pub user: String,
    pub key: String,
    pub conversation: String,
}

#[derive(Default, Clone, Debug, PartialEq)]
pub struct Draft {
    pub body: String,
    pub attachments: Vec<Value>,
}

impl Draft {
    pub fn empty(&self) -> bool {
        self.body.trim().is_empty() && self.attachments.is_empty()
    }
}

#[derive(Default)]
pub struct Drafts(HashMap<Target, Draft>);

impl Drafts {
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
    pub fn save(&mut self, target: Target, draft: Draft) {
        if draft.empty() {
            self.0.remove(&target);
        } else {
            self.0.insert(target, draft);
        }
    }
    pub fn take(&mut self, target: &Target) -> Draft {
        self.0.remove(target).unwrap_or_default()
    }
}

/// Each asynchronous producer owns one receiver. Replacing the generation also
/// invalidates work that has already been queued by that producer on the UI.
#[derive(Default)]
pub struct Generation {
    serial: u64,
    target: Option<Target>,
}
impl Generation {
    pub fn begin(&mut self, target: Target) -> u64 {
        self.serial = self.serial.wrapping_add(1);
        self.target = Some(target);
        self.serial
    }
    pub fn accepts(&self, id: u64, target: &Target) -> bool {
        self.serial == id && self.target.as_ref() == Some(target)
    }
    pub fn cancel(&mut self) {
        self.target = None;
    }
}

#[derive(Default)]
pub struct Visibility {
    enter: Option<Instant>,
    hide: Option<Instant>,
    over_pet: bool,
    over_panel: bool,
}
impl Visibility {
    pub fn pet_hover(&mut self, inside: bool, reveal: bool, now: Instant) {
        if !inside {
            self.enter = None;
        }
        if inside && reveal && !self.over_pet {
            self.enter = Some(now + Duration::from_millis(300));
        }
        self.over_pet = inside;
    }
    pub fn panel_hover(&mut self, inside: bool) {
        self.over_panel = inside;
    }
    pub fn activity(&mut self, now: Instant, timeout: Option<Duration>) {
        self.hide = timeout.map(|d| now + d);
    }
    pub fn reveal_due(&mut self, now: Instant) -> bool {
        if self.enter.is_some_and(|t| t <= now) {
            self.enter = None;
            self.over_pet
        } else {
            false
        }
    }
    pub fn hide_due(&self, now: Instant, blocked: bool) -> bool {
        !self.over_panel && !self.over_pet && !blocked && self.hide.is_some_and(|t| t <= now)
    }
}

/// All input coordinates are logical pixels, including the monitor origin.
pub fn near_pet(
    pet: [i32; 4],
    window: [i32; 2],
    bounds: [i32; 4],
    offset: Option<[i32; 2]>,
) -> [i32; 2] {
    let [x, y, w, h] = pet;
    let [ww, wh] = window;
    let [left, top, width, height] = bounds;
    let [dx, dy] =
        offset.unwrap_or_else(|| [(w - ww) / 2, if y - wh - 8 < top { h + 8 } else { -wh - 8 }]);
    [
        (x + dx).clamp(left, left + (width - ww).max(0)),
        (y + dy).clamp(top, top + (height - wh).max(0)),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    fn target(user: &str) -> Target {
        Target {
            user: user.into(),
            key: "a".into(),
            conversation: "7".into(),
        }
    }
    #[test]
    fn identity_change_cannot_steal_drafts() {
        let mut d = Drafts::default();
        let a = Draft {
            body: "周六".into(),
            attachments: vec![serde_json::json!({"name":"image.png"})],
        };
        d.save(target("1"), a.clone());
        assert!(d.take(&target("2")).empty());
        assert_eq!(d.take(&target("1")), a);
    }
    #[test]
    fn retry_rejects_late_events() {
        let mut g = Generation::default();
        let t = target("a");
        let old = g.begin(t.clone());
        let new = g.begin(t.clone());
        assert!(!g.accepts(old, &t));
        assert!(g.accepts(new, &t));
        g.cancel();
        assert!(!g.accepts(new, &t));
    }
    #[test]
    fn hover_delay_and_draft_protection() {
        let mut v = Visibility::default();
        let t = Instant::now();
        v.pet_hover(true, true, t);
        assert!(!v.reveal_due(t + Duration::from_millis(299)));
        assert!(v.reveal_due(t + Duration::from_millis(300)));
        v.pet_hover(false, true, t);
        v.activity(t, Some(Duration::from_secs(8)));
        assert!(!v.hide_due(t + Duration::from_secs(9), true));
        assert!(v.hide_due(t + Duration::from_secs(9), false));
    }
    #[test]
    fn placement_handles_negative_monitor_and_drag() {
        let b = [-1920, 0, 1920, 1080];
        let p = [-1910, 12, 200, 300];
        let s = [320, 107];
        assert_eq!(near_pet(p, s, b, None), [-1920, 320]);
        assert_eq!(near_pet(p, s, b, Some([44, 53])), [-1866, 65]);
    }
}
