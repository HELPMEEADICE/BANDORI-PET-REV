//! All layout and pointer arithmetic uses logical pixels relative to one output.
use serde::Deserialize;
use std::f64::consts::{FRAC_PI_2, TAU};

pub const SIDE: i32 = 380;
pub const CENTER: i32 = SIDE / 2;
pub const HALF: i32 = 40;
pub type Point = [i32; 2];

#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Screen {
    pub name: String,
    pub geometry: [i32; 4],
    pub available: [i32; 4],
    pub scale: f64,
}

#[derive(Clone, Default, Deserialize, Debug)]
#[serde(default)]
pub struct Position {
    pub x: f64,
    pub y: f64,
    pub coordinate_space: String,
    pub screen_name: Option<String>,
    pub screen_geometry: Option<[i32; 4]>,
    pub screens: Vec<Screen>,
    pub cursor: Point,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Placement {
    pub x: i32,
    pub y: i32,
    pub size: u32,
    pub screen: Screen,
}

impl Screen {
    fn contains(&self, [x, y]: Point) -> bool {
        let [l, t, w, h] = self.geometry;
        x >= l && y >= t && x < l.saturating_add(w) && y < t.saturating_add(h)
    }
}

impl Position {
    fn named(&self) -> Option<&Screen> {
        let name = self.screen_name.as_deref().filter(|s| !s.is_empty())?;
        self.screens
            .iter()
            .find(|s| s.name.eq_ignore_ascii_case(name))
    }
    pub fn point(&self) -> Point {
        match self.coordinate_space.as_str() {
            "output_center" => self
                .named()
                .or(self.screens.first())
                .map_or([0; 2], |screen| {
                    let [x, y, w, h] = screen.available;
                    [
                        x.saturating_add(w.saturating_sub(1) / 2),
                        y.saturating_add(h.saturating_sub(1) / 2),
                    ]
                }),
            "native_physical" => {
                let Some([x, y, w, h]) = self.screen_geometry.filter(|g| g[2] > 0 && g[3] > 0)
                else {
                    return self.cursor;
                };
                let screen = self
                    .named()
                    .or_else(|| {
                        let mut candidates =
                            self.screens.iter().filter(|s| s.geometry[..2] == [x, y]);
                        candidates.next().filter(|_| candidates.next().is_none())
                    })
                    .or_else(|| self.screens.first().filter(|_| self.screens.len() == 1));
                let Some(screen) = screen else {
                    return self.cursor;
                };
                let [l, t, width, height] = screen.geometry;
                [
                    l.saturating_add(
                        ((self.x - x as f64) * width as f64 / w as f64).round_ties_even() as i32,
                    ),
                    t.saturating_add(
                        ((self.y - y as f64) * height as f64 / h as f64).round_ties_even() as i32,
                    ),
                ]
            }
            _ => [
                self.x.round_ties_even() as i32,
                self.y.round_ties_even() as i32,
            ],
        }
    }
    pub fn place(&self, offsets: &[Point]) -> Placement {
        let p = self.point();
        let mut screen = self
            .screens
            .iter()
            .find(|s| s.contains(p))
            .or(self.screens.first())
            .cloned()
            .unwrap_or(Screen {
                name: String::new(),
                geometry: [0, 0, 1920, 1080],
                available: [0, 0, 1920, 1080],
                scale: 1.,
            });
        screen.scale = screen.scale.clamp(0.5, 8.);
        let bound = |i: usize| {
            // Include the center button, but leave animation padding off-screen if necessary.
            let lo = offsets.iter().map(|o| o[i]).min().unwrap_or(0).min(0) - HALF;
            let hi = offsets.iter().map(|o| o[i]).max().unwrap_or(0).max(0) + HALF;
            let min = screen.available[i].saturating_sub(lo);
            let max = screen.available[i]
                .saturating_add(screen.available[i + 2])
                .saturating_sub(hi);
            p[i].clamp(min, max.max(min)).saturating_sub(CENTER)
        };
        Placement {
            x: bound(0),
            y: bound(1),
            size: (SIDE as f64 * screen.scale).round() as u32,
            screen,
        }
    }
}

pub fn offsets(count: usize) -> Vec<Point> {
    (0..count)
        .map(|i| {
            // Match int() truncation including the asymmetric 54/55 offsets at n=3.
            let theta = -FRAC_PI_2 + TAU * i as f64 / count as f64;
            [(110. * theta.cos()) as i32, (110. * theta.sin()) as i32]
        })
        .collect()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Hit {
    Outside,
    Center,
    Item(usize),
}

pub fn hit(positions: &[Point], x: f64, y: f64) -> Hit {
    let (x, y) = (x.floor() as i32, y.floor() as i32);
    // QWidget sends events to the last (topmost) rectangular child, even while overlapping.
    if let Some(i) = positions
        .iter()
        .rposition(|&[l, t]| (l..l + HALF * 2).contains(&x) && (t..t + HALF * 2).contains(&y))
    {
        Hit::Item(i)
    } else if (x - CENTER).pow(2) + (y - CENTER).pow(2) < HALF * HALF {
        Hit::Center
    } else {
        Hit::Outside
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn qt_hit_order_and_bounds() {
        assert_eq!(offsets(3), [[0, -110], [95, 54], [-95, 55]]);
        assert_eq!(hit(&[[150, 150]; 4], 190., 190.), Hit::Item(3));
        assert_eq!(hit(&[[150, 40]], 229., 119.), Hit::Item(0));
        assert_eq!(hit(&[[150, 40]], 230., 119.), Hit::Outside);
        assert_eq!(hit(&[], 190., 229.), Hit::Center);
        assert_eq!(hit(&[], 190., 230.), Hit::Outside);
    }
    fn screen(name: &str, g: [i32; 4], scale: f64) -> Screen {
        Screen {
            name: name.into(),
            geometry: g,
            available: g,
            scale,
        }
    }
    #[test]
    fn mixed_dpi_native_and_appkit() {
        for scale in [1., 1.25, 1.5, 2.] {
            for [x, y] in [[0, 0], [3840, 120], [-2560, -400]] {
                let mut p = Position {
                    x: x as f64 + 400. * scale,
                    y: y as f64 + 300. * scale,
                    coordinate_space: "native_physical".into(),
                    screen_name: Some("XWAYLAND0".into()),
                    screen_geometry: Some([x, y, (1280. * scale) as i32, (720. * scale) as i32]),
                    screens: vec![screen("DP-1", [x, y, 1280, 720], scale)],
                    ..Default::default()
                };
                assert_eq!(p.point(), [x + 400, y + 300]);
                p.screens.clear();
                p.cursor = [200, 300];
                assert_eq!(p.point(), p.cursor);
                p.coordinate_space.clear();
                p.x = -420.;
                p.y = 300.;
                assert_eq!(p.point(), [-420, 300]);
            }
        }
    }
    #[test]
    fn out_of_range_native_coordinates_stay_on_screen() {
        let mut position = Position {
            x: f64::from(i32::MAX),
            y: f64::from(i32::MIN),
            coordinate_space: "native_physical".into(),
            screen_geometry: Some([0, 0, 1, 1]),
            screens: vec![screen("DP", [1280, -720, 1280, 720], 1.25)],
            ..Default::default()
        };
        assert_eq!(position.point(), [i32::MAX, i32::MIN]);
        let place = position.place(&offsets(4));
        assert_eq!(
            [place.x + CENTER + 110 + HALF, place.y + CENTER - 110 - HALF],
            [2560, -720]
        );
        position.coordinate_space = "output_center".into();
        position.screens[0].available = [i32::MAX, i32::MIN, 1280, 720];
        assert_eq!(position.point(), [i32::MAX, i32::MIN + 359]);
        assert_eq!(position.place(&[]).x, i32::MAX - CENTER);
    }

    #[test]
    fn corners_and_output_center() {
        for n in [3, 4, 8] {
            let offsets = offsets(n);
            for g in [[0, 0, 1920, 1040], [-1920, -200, 1920, 1040]] {
                let [x, y, w, h] = g;
                let mut p = Position {
                    screens: vec![screen("DP", g, 1.5)],
                    ..Default::default()
                };
                for a in [x, x + w - 1] {
                    for b in [y, y + h - 1] {
                        p.x = a as f64;
                        p.y = b as f64;
                        let r = p.place(&offsets);
                        for [axis, first, len, near] in
                            [[0, x - r.x, w, a - x], [1, y - r.y, h, b - y]]
                        {
                            let iter = offsets.iter().map(|o| CENTER + o[axis as usize]);
                            let lo = iter.clone().min().unwrap() - HALF;
                            let hi = iter.max().unwrap() + HALF;
                            assert!(lo >= first && hi <= first + len);
                            if near == 0 {
                                assert_eq!(lo, first)
                            } else {
                                assert_eq!(hi, first + len)
                            }
                        }
                    }
                }
                p.x = (x + 960) as f64;
                p.y = (y + 875) as f64;
                assert_eq!(p.place(&offsets).y + CENTER, y + 875);
                p.coordinate_space = "output_center".into();
                p.screen_name = Some("DP".into());
                p.screens
                    .insert(0, screen("HDMI", [1920, 0, 1080, 720], 1.));
                assert_eq!(p.point(), [x + 959, y + 519]);
            }
        }
    }
}
