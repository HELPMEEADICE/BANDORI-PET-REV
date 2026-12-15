use pet_util::Rng;

pub struct Wander {
    rng: Rng,
    target: Option<(i32, i32)>,
    rest: &'static str,
    remaining: f32,
    elapsed: f32,
}

impl Wander {
    pub fn new(rng: Rng) -> Self {
        Self {
            rng,
            target: None,
            rest: "idle",
            remaining: 0.,
            elapsed: 0.,
        }
    }

    pub fn reset(&mut self) {
        self.target = None;
        self.remaining = 0.;
        self.elapsed = 0.;
    }

    /// Window and work area are physical desktop rectangles. Return the new
    /// top-left corner and the ambient animation to show.
    pub fn step(
        &mut self,
        dt: f32,
        (x, y, w, h): (i32, i32, u32, u32),
        [left, top, width, height]: [i32; 4],
    ) -> ((i32, i32), &'static str) {
        if self.remaining > 0. {
            self.remaining -= dt;
            return ((x, y), self.rest);
        }
        let (tx, ty) = *self.target.get_or_insert_with(|| {
            (
                self.rng.range_i64(
                    left.into(),
                    i64::from(left) + i64::from(width) - i64::from(w),
                ) as i32,
                self.rng.range_i64(
                    top.into(),
                    i64::from(top) + i64::from(height) - i64::from(h),
                ) as i32,
            )
        });
        let (dx, dy) = (tx - x, ty - y);
        if dx.abs() + dy.abs() < 8 {
            self.target = None;
            self.remaining = self.rng.range_f32(1.2, 3.5);
            self.rest = *self.rng.pick(&["idle", "waiting", "review"]).unwrap();
            return ((x, y), self.rest);
        }
        self.elapsed += dt;
        let steps = (self.elapsed / 0.033) as i32;
        self.elapsed -= steps as f32 * 0.033;
        let animation = match dx.cmp(&0) {
            std::cmp::Ordering::Greater => "running_right",
            std::cmp::Ordering::Less => "running_left",
            std::cmp::Ordering::Equal => "running_alt",
        };
        (
            (
                x + dx.clamp(-3 * steps, 3 * steps),
                y + dy.clamp(-2 * steps, 2 * steps),
            ),
            animation,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn respects_work_area_cadence_direction_and_pause() {
        let mut w = Wander::new(Rng::seeded(42));
        let work = [-300, 10, 100, 100];
        let rect = (-270, 30, 100, 100);
        assert_eq!(w.step(0.016, rect, work), ((-270, 30), "running_left"));
        assert_eq!(w.step(0.017, rect, work), ((-273, 28), "running_left"));
        let rest = w.step(0.033, (-300, 10, 100, 100), work);
        assert!(!rest.1.starts_with("running"));
        assert_eq!(w.step(0.033, (-300, 10, 100, 100), work), rest);
        w.reset();
        assert_eq!(
            w.step(0.066, (-320, 10, 100, 100), work),
            ((-314, 10), "running_right")
        );
    }
}
