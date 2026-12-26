//! The button which triggered SHOW may still be down. Once it is released,
//! an active drag must be checked on *every* sample, including when the
//! button went down over an item and the pointer subsequently left it.
#[derive(Default)]
pub(crate) struct OutsideGate {
    request: u64,
    ignore_until_release: bool,
}

impl OutsideGate {
    pub(crate) fn show(&mut self, request: u64, down: bool) {
        self.request = request;
        self.ignore_until_release = down;
    }

    pub(crate) fn current(&self, request: u64) -> bool {
        self.request == request
    }

    pub(crate) fn sample(&mut self, request: u64, down: bool) -> bool {
        if !self.current(request) {
            return false;
        }
        if !down {
            self.ignore_until_release = false;
        }
        down && !self.ignore_until_release
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn suppress_opening_press_then_track_the_entire_drag() {
        let mut gate = OutsideGate::default();
        gate.show(1, true);
        assert!(!gate.sample(1, true));
        assert!(!gate.sample(1, true));
        assert!(!gate.sample(1, false));
        assert!(gate.sample(1, true));
        assert!(gate.sample(1, true));
        assert!(!gate.sample(1, false));
    }

    #[test]
    fn replacing_a_visible_menu_discards_stale_button_samples() {
        let mut gate = OutsideGate::default();
        gate.show(4, false);
        assert!(gate.sample(4, true));
        gate.show(5, true);
        assert!(!gate.current(4));
        assert!(!gate.sample(4, false));
        assert!(!gate.sample(5, true));
        assert!(!gate.sample(5, false));
        assert!(gate.sample(5, true));
    }
}
