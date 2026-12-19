//! Rasterize the attachment drop frame at the actual device-pixel origin.
//! The two straight-edge axes each restart the dash pattern at their corner.
use crate::compact_paint::raster::{Path, Point as P, Surface};
use slint::{Image, Rgba8Pixel, SharedPixelBuffer};

// A software-rendered Slint solid truncates both premultiplied terms.
// Factor the rounded source-over transfer into two such integer operations.
// The first layer carries the half-step into the second division. This
// matches the target for every possible opaque destination channel.
fn tint_layers(dark: bool) -> [[u8; 4]; 2] {
    if dark {
        [[4, 4, 4, 155], [12, 20, 36, 128]]
    } else {
        [[238, 238, 251, 185], [240, 252, 255, 129]]
    }
}

pub(crate) fn install(window: &crate::ChatWindow) {
    window.on_drop_tint(|dark, upper| {
        let [r, g, b, a] = tint_layers(dark)[upper as usize];
        slint::Color::from_argb_u8(a, r, g, b)
    });
    window.on_paint_drop(|width, height, dpi, dark, accent, part, x, y, footer| {
        let scale = f64::from(dpi);
        let w = f64::from(width);
        let h = f64::from(height);
        let (x, y) = (f64::from(x) * scale, f64::from(y) * scale);
        let width = ((x + w * scale).round() - x.round()) as usize;
        let height = ((y + h * scale).round() - y.round()) as usize;
        if width == 0 || height == 0 || width.saturating_mul(height) > 12_000_000 || scale <= 0. {
            return Image::default();
        }
        let mut canvas = Surface::new(width, height, scale);
        let origin = P((x - x.round()) / scale, (y - y.round()) / scale);
        let ink = [accent.red(), accent.green(), accent.blue(), 255];
        let base = if dark { [15, 17, 23] } else { [245, 247, 251] };
        let tint = if dark {
            [8, 13, 22, 205]
        } else {
            [238, 244, 253, 220]
        };
        let overlay = over(base, tint);
        let paper = over(
            overlay,
            if dark {
                [22, 30, 44, 242]
            } else {
                [255, 255, 255, 245]
            },
        );
        if part < 2 {
            canvas.css_coverage();
        }
        match part {
            0 => {
                fringe(&mut canvas, origin, w, h, width, tint);
                frame(&mut canvas, origin, w, h, ink);
                let bar = if dark { [21, 25, 35] } else { [255; 3] };
                let foot = if dark { [19, 23, 32] } else { [238, 243, 251] };
                let end = (f64::from(footer) * scale).round();
                let first = ((x + scale).ceil() - x.round()) as usize;
                let last = ((x + (w - 1.) * scale).floor() - x.round()) as usize;
                let top = ((y + scale).ceil() - y.round()) as usize;
                let bottom = ((y + (h - 1.) * scale).floor() - y.round()) as usize;
                for (row, line) in canvas.pixels.chunks_exact_mut(width).enumerate() {
                    let screen_y = y.round() + row as f64;
                    let bg = if screen_y < (58. * scale).round() {
                        bar
                    } else if screen_y >= end {
                        foot
                    } else {
                        base
                    };
                    let inner = over(bg, tint);
                    for (col, pixel) in line.iter_mut().enumerate() {
                        let inside = (first..last).contains(&col) && (top..bottom).contains(&row);
                        preserve_rounding(pixel, if inside { inner } else { bg });
                    }
                }
            }
            1 => {
                // QSS paints the panel from the centreline outward, using a
                // single round-to-nearest division for each premultiplied layer.
                let card = rounded(origin + P(0.5, 0.5), w - 1., h - 1., 17.5);
                canvas.fill(&card, 0., [paper[0], paper[1], paper[2], 255]);
                canvas.stroke(&card, 1., ink);
                // The software renderer truncates dst*(1-alpha). Carry the
                // missing fractional part on anti-aliased edges, retaining
                // transparency wherever the overlay is still visible.
                for pixel in &mut canvas.pixels {
                    preserve_rounding(pixel, overlay);
                }
            }
            _ => {
                canvas.pixels.fill([paper[0], paper[1], paper[2], 255]);
                canvas.fill(&rounded(origin, w, h, w.min(h) / 2.), 0., ink);
                // QRect::center uses the inclusive integer rectangle.
                let center = origin + P(((w - 1.) * 0.5).floor(), ((h - 1.) * 0.5).floor());
                for (width, height) in [(19., 3.), (3., 19.)] {
                    let p = rounded(center - P(width, height) * 0.5, width, height, 1.5);
                    canvas.fill(&p, 0., [255; 4]);
                }
            }
        }
        Image::from_rgba8_premultiplied(SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
            canvas.pixels.as_flattened(),
            width as u32,
            height as u32,
        ))
    });
}

fn preserve_rounding(pixel: &mut [u8; 4], paper: [u8; 3]) {
    let a = pixel[3];
    if a > 0 && a < 255 {
        for (c, bg) in pixel[..3].iter_mut().zip(paper) {
            let product = u16::from(bg) * u16::from(255 - a);
            if product % 255 >= 128 && *c < a {
                *c += 1;
            }
        }
    }
}

fn over(bg: [u8; 3], fg: [u8; 4]) -> [u8; 3] {
    let product = |a: u8, b: u8| ((u16::from(a) * u16::from(b) + 127) / 255) as u8;
    std::array::from_fn(|i| product(fg[i], fg[3]) + product(bg[i], 255 - fg[3]))
}

fn rounded(p: P, w: f64, h: f64, r: f64) -> Path {
    let k = r * 0.5522847498307936;
    let mut path = Path::start(p + P(r, 0.));
    path.line(p + P(w - r, 0.));
    path.curve(p + P(w - r + k, 0.), p + P(w, r - k), p + P(w, r));
    path.line(p + P(w, h - r));
    path.curve(p + P(w, h - r + k), p + P(w - r + k, h), p + P(w - r, h));
    path.line(p + P(r, h));
    path.curve(p + P(r - k, h), p + P(0., h - r + k), p + P(0., h - r));
    path.line(p + P(0., r));
    path.curve(p + P(0., r - k), p + P(r - k, 0.), p + P(r, 0.));
    path
}

// Slint fills the fully covered device pixels inside the frame. On a
// fractional scale its four straight edges can cut through a pixel. Paint
// only those partial rows/columns here, before compositing the dashes.
fn fringe(canvas: &mut Surface, p: P, w: f64, h: f64, stride: usize, tint: [u8; 4]) {
    let scale = canvas.scale;
    let a = (p + P(1., 1.)) * scale;
    let b = (p + P(w - 1., h - 1.)) * scale;
    let color = |coverage: f64| {
        let alpha = (f64::from(tint[3]) * coverage).round() as u8;
        let mut c = tint.map(|v| ((u16::from(v) * u16::from(alpha) + 127) / 255) as u8);
        c[3] = alpha;
        c
    };
    for (first, last, side, amount, vertical) in [
        (p.0 + 18., p.0 + w - 18., a.1, a.1.ceil() - a.1, false),
        (p.0 + 18., p.0 + w - 18., b.1, b.1.fract(), false),
        (p.1 + 18., p.1 + h - 18., a.0, a.0.ceil() - a.0, true),
        (p.1 + 18., p.1 + h - 18., b.0, b.0.fract(), true),
    ] {
        if amount <= 0. {
            continue;
        }
        let edge = side.floor() as usize;
        let paint = color(amount);
        for i in (first * scale).round() as usize..(last * scale).round() as usize {
            let index = if vertical {
                i * stride + edge
            } else {
                edge * stride + i
            };
            if let Some(pixel) = canvas.pixels.get_mut(index) {
                *pixel = paint;
            }
        }
    }
}

fn frame(canvas: &mut Surface, p: P, w: f64, h: f64, ink: [u8; 4]) {
    const R: f64 = 18.;
    const LINE: f64 = 2.;
    let mut dash = |start: P, dir: P, across: P, length: f64| {
        let mut t = R + LINE / 2.;
        while t < length - R - LINE / 2. {
            let a = start + dir * t;
            let b = start + dir * (t + 4. * LINE).min(length - R - LINE / 2.);
            let mut shape = Path::start(a);
            for v in [b, b + across * LINE, a + across * LINE, a] {
                shape.line(v);
            }
            canvas.fill(&shape, 0., ink);
            t += 6. * LINE;
        }
    };
    let (dx, dy) = (P(1., 0.), P(0., 1.));
    dash(p, dx, dy, w);
    dash(p + dy * h, dx, dy * (-1.), w);
    dash(p, dy, dx, h);
    dash(p + dx * w, dy, dx * (-1.), h);
    // At a corner each adjoining border draws its own half of the arc.
    let half = std::f64::consts::FRAC_PI_4;
    for sx in [-1., 1.] {
        for sy in [-1., 1.] {
            let center = p + P(
                if sx < 0. { R } else { w - R },
                if sy < 0. { R } else { h - R },
            );
            let point = |angle: f64, r: f64| center + P(sx * angle.cos(), sy * angle.sin()) * r;
            let mut arc = |a: f64, b: f64| {
                let mut path = Path::start(point(a, R));
                for step in 1..=10 {
                    path.line(point(a + (b - a) * step as f64 / 10., R));
                }
                for step in (0..=10).rev() {
                    path.line(point(a + (b - a) * step as f64 / 10., R - LINE));
                }
                path.line(point(a, R));
                canvas.fill(&path, 0., ink);
            };
            let length = half * (R - LINE / 2.);
            let gap = 6. * LINE - LINE / 2.;
            let ext = 4. * LINE + LINE / 2.;
            let tail = (length - gap) / (R - LINE / 2.);
            arc(0., tail);
            arc(half - ext / (R - LINE / 2.), half + ext / (R - LINE / 2.));
            arc(2. * half - tail, 2. * half);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tint_transfer_matches_all_opaque_channel_values() {
        for (dark, tint) in [(true, [8, 13, 22, 205]), (false, [238, 244, 253, 220])] {
            for channel in 0..=255 {
                let mut out = [channel; 3];
                for layer in tint_layers(dark) {
                    let a = u16::from(layer[3]);
                    for (dst, src) in out.iter_mut().zip(layer) {
                        *dst = (u16::from(src) * a / 255 + u16::from(*dst) * (255 - a) / 255) as u8;
                    }
                }
                assert_eq!(out, over([channel; 3], tint));
            }
        }
    }

    #[test]
    fn frame_dash_period_is_measured_in_logical_pixels() {
        for scale in [1., 1.25, 1.5] {
            let width = (144. * scale) as usize;
            let mut image = Surface::new(width, width, scale);
            frame(&mut image, P(0., 0.), 144., 144., [255; 4]);
            let at = |x: f64, y: f64| {
                image.pixels[(y * scale) as usize * width + (x * scale) as usize][3]
            };
            for index in 0..7 {
                let x = 23. + 12. * index as f64;
                assert_eq!(at(x, 1.), 255);
                assert_eq!(at(1., x), 255);
                assert_eq!(at(x + 6., 1.), 0);
                assert_eq!(at(1., x + 6.), 0);
            }
            assert_eq!(at(72., 72.), 0);
        }
    }

    #[test]
    fn tint_does_not_overlap_the_opaque_part_of_an_edge() {
        let mut canvas = Surface::new(120, 120, 1.5);
        fringe(&mut canvas, P(0., 0.), 80., 80., 120, [250, 242, 240, 220]);
        for j in [1, 118] {
            assert_eq!(canvas.pixels[60 * 120 + j][3], 110);
            assert_eq!(canvas.pixels[j * 120 + 60][3], 110);
        }
        assert_eq!(canvas.pixels[2 * 120 + 60][3], 0);
        assert_eq!(canvas.pixels[60 * 120][3], 0);
    }

    #[test]
    fn translucent_paper_rounds_every_layer_separately() {
        let overlay = over([245, 247, 251], [238, 244, 253, 220]);
        assert_eq!(over(overlay, [255, 255, 255, 245]), [254, 255, 255]);
        let overlay = over([15, 17, 23], [8, 13, 22, 205]);
        assert_eq!(over(overlay, [22, 30, 44, 242]), [21, 29, 43]);
    }
}
