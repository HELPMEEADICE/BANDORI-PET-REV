//! Time in milliseconds. Integer positions reflect QVariant's QPoint interpolator.
use crate::geometry::{Point, CENTER, HALF};

pub const SHOW: f64 = 180.;
pub const HIDE: f64 = 120.;
pub const LOCK: f64 = 180.;

fn in_back(t: f64) -> f64 {
    t * t * (2.70158 * t - 1.70158)
}
fn out_back(t: f64) -> f64 {
    1. - in_back(1. - t)
}
fn cubic(t: f64) -> f64 {
    if t < 0.5 {
        4. * t * t * t
    } else {
        1. - 4. * (1. - t).powi(3)
    }
}
fn progress(ms: f64, duration: f64) -> f64 {
    (ms / duration).clamp(0., 1.)
}

#[derive(Clone, Debug)]
pub struct Frame {
    pub positions: Vec<Point>,
    pub opacity: f64,
    pub center_opacity: f64,
    pub center_scale: f64,
}

impl Frame {
    pub fn open(offsets: &[Point], ms: f64) -> Self {
        let travel = out_back(progress(ms, SHOW));
        let center = out_back(progress(ms, 150.));
        Self {
            positions: offsets
                .iter()
                .map(|o| o.map(|x| CENTER - HALF + (x as f64 * travel).round() as i32))
                .collect(),
            opacity: progress(ms, 130.),
            center_opacity: center,
            center_scale: 0.72 + 0.28 * center,
        }
    }
    pub fn close(&self, offsets: &[Point], ms: f64) -> Self {
        // A dismissal interrupts the current trajectory at its actual pixel position.
        let travel = in_back(progress(ms, HIDE));
        let center = self.center_opacity * (1. - in_back(progress(ms, 100.)));
        Self {
            positions: self
                .positions
                .iter()
                .zip(offsets)
                .map(|(p, o)| std::array::from_fn(|i| p[i] - (o[i] as f64 * travel).round() as i32))
                .collect(),
            opacity: 1. - progress(ms, 80.),
            center_opacity: center,
            center_scale: 0.72 + 0.28 * center,
        }
    }
    pub fn lock(&mut self, ms: f64) -> bool {
        let value = cubic(progress(ms, LOCK));
        self.center_opacity = (2. * value - 1.).abs();
        self.center_scale = 0.84 + 0.16 * self.center_opacity;
        value >= 0.5
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::geometry::offsets;
    #[test]
    fn legacy_samples() {
        let o = offsets(4);
        for (ms, y) in [
            (0, 150),
            (18, 105),
            (45, 60),
            (90, 30),
            (135, 33),
            (162, 38),
            (180, 40),
        ] {
            assert_eq!(Frame::open(&o, ms as f64).positions[0], [150, y]);
        }
        let mut f = Frame::open(&o, 90.);
        assert!((f.center_opacity - 1.09935168).abs() < 1e-8);
        assert!(!f.lock(45.));
        assert_eq!(f.center_opacity, 0.875);
        assert!(f.lock(90.));
        assert_eq!(f.center_scale, 0.84);
        assert!(f.lock(180.));
        assert_eq!(f.center_opacity, 1.);
        let closing = Frame::open(&o, SHOW).close(&o, 60.);
        assert_eq!(closing.positions[0], [150, 30]);
        assert_eq!(closing.opacity, 0.25);
        assert!((closing.center_opacity - 1.02902752).abs() < 1e-8);
        let early = Frame::open(&o, 45.);
        assert_eq!(early.close(&o, 0.).positions, early.positions);
        for hz in [60., 90., 120., 144., 165.] {
            let frame_ms = 1000. / hz;
            assert_eq!(
                Frame::open(&o, (SHOW / frame_ms).ceil() * frame_ms).positions[0],
                [150, 40]
            );
        }
    }
}
