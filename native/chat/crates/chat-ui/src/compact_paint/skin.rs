use super::raster::{Path, Point as P, Surface};

const K: f64 = 0.5522847498;
const DARK: [u8; 4] = [36, 36, 42, 255];
const WHITE: [u8; 4] = [255; 4];

type Color = [u8; 4];
fn alpha(c: Color, a: u8) -> Color {
    [c[0], c[1], c[2], a]
}

pub(crate) fn rounded(x: f64, y: f64, w: f64, h: f64, r: f64) -> Path {
    let r = r.min(w * 0.5).min(h * 0.5);
    let (right, bottom, d) = (x + w, y + h, r * (1.0 - K));
    let mut p = Path::start(P(x, y + r));
    p.curve(P(x, y + d), P(x + d, y), P(x + r, y));
    p.line(P(right - r, y));
    p.curve(P(right - d, y), P(right, y + d), P(right, y + r));
    p.line(P(right, bottom - r));
    p.curve(
        P(right, bottom - d),
        P(right - d, bottom),
        P(right - r, bottom),
    );
    p.line(P(x + r, bottom));
    p.curve(P(x + d, bottom), P(x, bottom - d), P(x, bottom - r));
    p.line(P(x, y + r));
    p
}

fn speech(w: f64, h: f64, tail: f64) -> Path {
    let right = w - 6.0;
    let bottom = h - 23.0;
    let r = 28.0f64.min((bottom - 5.0) / 2.0);
    let tip = tail.clamp(24.0 + r, right - r - 18.0);
    let mut p = Path::start(P(6.0 + r, 7.0));
    p.curve(
        P(6.0 + w * 0.35, 3.0),
        P(right - r, 5.0),
        P(right - 8.0, 5.0 + r * 0.7),
    );
    p.curve(
        P(right + 1.0, 5.0 + r),
        P(right + 1.0, bottom - r * 0.6),
        P(right - 9.0, bottom - 8.0),
    );
    p.curve(
        P(right - 18.0, bottom + 1.0),
        P(tip + 26.0, bottom + 1.0),
        P(tip + 14.0, bottom),
    );
    p.line(P(tip, h - 6.0));
    p.line(P(tip - 11.0, bottom - 1.0));
    p.curve(
        P(6.0 + r, bottom + 3.0),
        P(5.0, bottom - 3.0),
        P(6.0, 5.0 + r),
    );
    p.curve(P(6.0, 13.0), P(14.0, 8.0), P(6.0 + r, 7.0));
    p
}

fn line(a: P, b: P, r: f64) -> Path {
    let n = (b - a).normal() * r;
    let d = P(-n.1, n.0);
    let mut p = Path::start(a + n);
    p.line(b + n);
    p.curve(b + n + d * K, b + d + n * K, b + d);
    p.curve(b + d - n * K, b - n + d * K, b - n);
    p.line(a - n);
    p.curve(a - n - d * K, a - d - n * K, a - d);
    p.curve(a - d + n * K, a + n - d * K, a + n);
    p
}

pub(super) struct Skin {
    pub speech: bool,
    pub passive: bool,
    pub tail: f64,
    pub accent: Color,
    pub alpha: u8,
    pub output: f64,
    pub input: f64,
    pub focus: bool,
    pub hover: bool,
    pub pressed: bool,
    pub busy: bool,
}

impl Skin {
    fn light(&self) -> bool {
        let [r, g, b, _] = self.accent.map(u32::from);
        r * 299 + g * 587 + b * 114 > 170000
    }

    fn button(&self, surface: &mut Surface, x: f64, y: f64, size: f64) {
        let fill = if self.speech {
            if self.pressed {
                [32, 35, 41, 255]
            } else if self.hover {
                [80, 86, 96, 255]
            } else {
                [48, 52, 59, 255]
            }
        } else if self.pressed {
            alpha(self.accent.map(|v| (v as f64 / 1.16).round() as u8), 255)
        } else {
            alpha(self.accent, if self.hover { 255 } else { 236 })
        };
        let ink = if self.speech || !self.light() {
            WHITE
        } else {
            [36, 18, 26, 255]
        };
        let d = size - 2.0;
        surface.fill(&rounded(x + 1.0, y + 1.0, d, d, d * 0.5), 0.0, fill);
        let mid = size * 0.5;
        if self.busy {
            let P(cx, cy) = P(x + mid, y + mid);
            let mut square = Path::start(P(cx - 5.0, cy - 5.0));
            square.line(P(cx + 5.0, cy - 5.0));
            square.line(P(cx + 5.0, cy + 5.0));
            square.line(P(cx - 5.0, cy + 5.0));
            square.line(P(cx - 5.0, cy - 5.0));
            surface.fill(&square, 0.0, ink);
            return;
        }
        let arrow = (d * 0.32).max(8.0);
        let r = (arrow * 0.22).round_ties_even().max(2.0) * 0.5;
        let point = |u: f64, v: f64| {
            P(
                x + (mid + u * arrow).round_ties_even(),
                y + (mid + v * arrow).round_ties_even(),
            )
        };
        let top = point(0.0, -0.65);
        for end in [point(0.0, 0.65), point(-0.48, -0.12), point(0.48, -0.12)] {
            surface.fill(&line(top, end, r), 0.0, ink);
        }
    }

    pub fn draw(&self, width: usize, height: usize, scale: f64) -> Surface {
        let w = (width as f64 / scale).round();
        let h = (height as f64 / scale).round();
        let mut surface = Surface::new(width, height, scale);
        let panel = if self.speech {
            WHITE
        } else {
            alpha(self.accent, self.alpha.saturating_add(56).clamp(92, 226))
        };
        let border = if self.speech {
            DARK
        } else {
            alpha(self.accent, self.alpha.saturating_add(72).clamp(86, 218))
        };
        let shadow = if self.speech {
            24
        } else if panel[3] > 170 {
            55
        } else {
            38
        };
        let outline = if self.speech {
            speech(w, h, self.tail)
        } else {
            rounded(4., 4., w - 8., h - 8., 16.)
        };
        surface.fill(&outline, 3.0, [0, 0, 0, shadow]);
        surface.fill(&outline, 0.0, panel);
        surface.stroke(&outline, if self.speech { 1.8 } else { 1.0 }, border);
        let light = self.light();
        let subtle = if self.speech {
            [217, 221, 227, 255]
        } else {
            alpha(WHITE, if light { 86 } else { 44 })
        };
        let radius = (w / 28.0).floor().clamp(10.0, 13.0);
        let (left, top) = if self.speech { (22., 18.) } else { (10., 10.) };
        let inset = |y: f64, h: f64| {
            rounded(
                left + 0.5,
                y + 0.5,
                w - 2.0 * left - 1.0,
                h - 1.0,
                radius - 0.5,
            )
        };
        if !self.speech {
            let path = inset(top, self.output);
            let stroke = if self.focus {
                alpha(self.accent, self.alpha.saturating_add(78).min(230))
            } else {
                subtle
            };
            surface.clip(left, top, w - left, top + self.output);
            surface.fill(
                &path,
                0.,
                if light {
                    alpha(WHITE, 42)
                } else {
                    [0, 0, 0, 34]
                },
            );
            surface.frame(&path, stroke);
        }
        if !self.passive {
            let y = top + self.output + 7.;
            let path = inset(y, self.input);
            let fill = if self.speech {
                [244, 245, 247, 255]
            } else if light {
                alpha(WHITE, 56)
            } else {
                [0, 0, 0, 42]
            };
            surface.clip(left, y, w - left, y + self.input);
            surface.fill(&path, 0., fill);
            surface.frame(&path, subtle);
            let size = (self.input - 8.).max(28.);
            self.button(&mut surface, w - left - size - 5., y + 5., size);
        }
        surface
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn moving_the_tip_uses_the_new_pet_center_at_any_dpi() {
        let mut skin = Skin {
            speech: true,
            passive: true,
            tail: 0.,
            accent: WHITE,
            alpha: 112,
            output: 68.,
            input: 40.,
            focus: false,
            hover: false,
            pressed: false,
            busy: false,
        };
        for scale in [1.0_f64, 1.25, 1.5, 1.75] {
            let w = (scale * 288.).round() as usize;
            let h = (scale * 122.).round() as usize;
            for tip in [97., 187.] {
                skin.tail = tip;
                let canvas = skin.draw(w, h, scale);
                let row = (
                    (tip * scale).round() as usize,
                    (110. * scale).round() as usize * w,
                );
                assert_eq!(canvas.pixels[row.1 + row.0], WHITE);
                assert_eq!(canvas.pixels[row.1 + w / 2], [0; 4]);
                assert!(canvas
                    .pixels
                    .iter()
                    .all(|[r, g, b, a]| r <= a && g <= a && b <= a));
            }
        }
    }

    #[test]
    fn accent_and_hover_only_change_the_intended_surfaces() {
        let mut skin = Skin {
            speech: false,
            passive: false,
            tail: 144.,
            accent: [255, 255, 85, 255],
            alpha: 192,
            output: 44.,
            input: 38.,
            focus: false,
            hover: false,
            pressed: false,
            busy: false,
        };
        let base = skin.draw(300, 109, 1.);
        skin.hover = true;
        let hover = skin.draw(300, 109, 1.);
        assert_eq!(&base.pixels[..66 * 300], &hover.pixels[..66 * 300]);
        assert_eq!(hover.pixels[80 * 300 + 260], skin.accent);
        assert_ne!(base.pixels[80 * 300 + 260], skin.accent);
        assert_eq!(hover.pixels[0], [0; 4]);
    }
}
