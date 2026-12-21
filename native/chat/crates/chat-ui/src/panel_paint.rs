//! Vector drawing hooks for chat message panels.
use crate::compact_paint::raster::{Path, Point as P, Surface};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};
use std::{cell::RefCell, collections::VecDeque};

type PanelKey = ([u32; 10], [u32; 3]);
const PIXEL_LIMIT: usize = 2_000_000;

fn rgba(c: Color) -> [u8; 4] {
    [c.red(), c.green(), c.blue(), c.alpha()]
}

// Quadratic corners with their control point at the square corner are
// intentionally fuller than the circular arcs used by the compact controls.
fn panel(a: P, b: P, radii: [f64; 4]) -> Path {
    let [tl, tr, br, bl] = radii;
    let start = P(a.0 + tl, a.1);
    let mut path = Path::start(start);
    for (from, corner, to) in [
        (P(b.0 - tr, a.1), P(b.0, a.1), P(b.0, a.1 + tr)),
        (P(b.0, b.1 - br), b, P(b.0 - br, b.1)),
        (P(a.0 + bl, b.1), P(a.0, b.1), P(a.0, b.1 - bl)),
        (P(a.0, a.1 + tl), a, start),
    ] {
        path.line(from);
        if from == to {
            continue;
        }
        path.curve(
            (from + corner * 2.) * (1. / 3.),
            (to + corner * 2.) * (1. / 3.),
            to,
        );
    }
    path
}

type ShapeCache = VecDeque<(PanelKey, usize, Image)>;

// RoundedPanel draws the three pens in this order on the same closed
// contour. Compute the phase from the tick so long replies don't accumulate
// single-precision timer drift. The original alpha conversion truncates.
fn wave_pens(frame: u32) -> [(f64, [u8; 4]); 3] {
    let phase = (f64::from(frame) * 0.34) % std::f64::consts::TAU;
    std::array::from_fn(|i| {
        let base = [150., 90., 45.][i];
        let wave = ((phase + i as f64 * 0.85).sin() + 1.) * 0.5;
        let alpha = (base * (0.45 + 0.55 * wave)) as u8;
        (2. + i as f64 * 1.35 + 1.2 * wave, [255, 105, 180, alpha])
    })
}

#[derive(Clone, Copy)]
struct Panel {
    size: [f32; 2],
    scale: f32,
    origin: [f32; 2],
    radii: [f32; 4],
    thickness: f32,
    colors: [Color; 3],
}

impl Panel {
    fn physical_size(self) -> [usize; 2] {
        std::array::from_fn(|i| (self.size[i] * self.scale + self.origin[i]).round() as usize)
    }

    // Keep the complete corner curves, the outside half of the widest
    // possible pen (5.9 DIP), and an antialias sample on each side. Reduce
    // each uniform straight run to one physical pixel. Short runs stay intact.
    fn tile_size(self, size: [usize; 2]) -> [usize; 2] {
        let radius = self.radii.into_iter().fold(0., f32::max);
        let cap = ((radius + (self.thickness + 5.9) * 0.5) * self.scale).ceil() as usize;
        let limit = cap.saturating_add(1).saturating_mul(2).saturating_add(1);
        size.map(|v| v.min(limit))
    }

    fn draw(self, [width, height]: [usize; 2], frame: Option<u32>) -> Surface {
        let [w, h] = self.size.map(f64::from);
        let [full_width, full_height] = self.physical_size();
        let [dx, dy] = self.origin.map(f64::from);
        let [paper, fill, edge] = self.colors;
        let scale = f64::from(self.scale);
        let origin = P(dx, dy) * (1. / scale);
        let inset = f64::from(self.thickness) * 0.5;
        // Subtract *whole device pixels* from the far sides so fractional
        // DPI coverage is identical when the long straight runs are restored.
        let removed = P((full_width - width) as f64, (full_height - height) as f64) * (1. / scale);
        let path = panel(
            origin + P(inset, inset),
            origin + P(w - inset, h - inset) - removed,
            self.radii.map(f64::from),
        );
        let mut canvas = Surface::new(width, height, scale);
        if paper.alpha() == 255 {
            canvas.pixels.fill(rgba(paper));
        }
        canvas.fill(&path, 0., rgba(fill));
        if let Some(frame) = frame {
            for (pen, color) in wave_pens(frame) {
                canvas.stroke(&path, pen, color);
            }
        }
        if edge.alpha() > 0 {
            canvas.stroke(&path, self.thickness.into(), rgba(edge));
        }
        canvas
    }

    fn key(self, tile: [usize; 2]) -> PanelKey {
        // Straight runs differ by whole pixels. Retain the fractional far
        // edge so different DPI phases never share antialias coverage.
        let full = self.physical_size();
        let [w, h] =
            std::array::from_fn(|i| self.size[i] * self.scale - (full[i] - tile[i]) as f32);
        let [dx, dy] = self.origin;
        let [tl, tr, br, bl] = self.radii;
        (
            [w, h, self.scale, dx, dy, tl, tr, br, bl, self.thickness].map(f32::to_bits),
            self.colors.map(|color| color.as_argb_encoded()),
        )
    }

    fn image(self, frame: Option<u32>, cache: &RefCell<ShapeCache>) -> Image {
        let size = self.physical_size();
        let [width, height] = if frame.is_some() || size[0].saturating_mul(size[1]) >= 32_768 {
            self.tile_size(size)
        } else {
            size
        };
        if width == 0
            || height == 0
            || width.saturating_mul(height) > PIXEL_LIMIT
            || self.scale <= 0.
        {
            return Image::default();
        }
        // No animation frame ever looks up or evicts a static panel.
        let key = frame.is_none().then(|| self.key([width, height]));
        if let Some(key) = key {
            if let Some((_, _, image)) = cache.borrow().iter().find(|(item, _, _)| *item == key) {
                return image.clone();
            }
        }
        let canvas = self.draw([width, height], frame);
        let pixels = SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
            canvas.pixels.as_flattened(),
            width as u32,
            height as u32,
        );
        let image = Image::from_rgba8_premultiplied(pixels);
        if let Some(key) = key {
            let mut cached = cache.borrow_mut();
            cached.push_back((key, width * height, image.clone()));
            while cached.len() > 48
                || cached.iter().map(|(_, size, _)| size).sum::<usize>() > PIXEL_LIMIT
            {
                cached.pop_front();
            }
        }
        image
    }
}

pub fn install(p: crate::PanelPaint<'_>) {
    // During a scroll only the fractional part of the device origin can
    // change edge coverage. Reuse those phases across matching bubbles.
    // The cache is window-local and holds no text or attachment data.
    let shapes = RefCell::new(ShapeCache::new());
    p.on_panel(
        move |w, h, scale, dx, dy, tl, tr, br, bl, thickness, paper, fill, edge, frame| {
            Panel {
                size: [w, h],
                scale,
                origin: [dx, dy],
                radii: [tl, tr, br, bl],
                thickness,
                colors: [paper, fill, edge],
            }
            .image(u32::try_from(frame).ok(), &shapes)
        },
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bubble() -> Panel {
        Panel {
            size: [137., 79.],
            scale: 1.,
            origin: [0., 0.],
            radii: [6., 18., 18., 18.],
            thickness: 1.,
            colors: [
                Color::from_rgb_u8(15, 17, 23),
                Color::from_rgb_u8(27, 31, 41),
                Color::from_rgb_u8(57, 65, 90),
            ],
        }
    }

    #[test]
    fn playback_starts_at_zero_and_advances_all_three_pens() {
        for (frame, alpha, widths) in [
            (0, [108, 83, 44], [2.6, 4.40076824, 5.89499889]),
            (1, [122, 88, 43], [2.80009226, 4.50702138, 5.83515719]),
            (14, [67, 49, 34], [2.00067991, 3.57591227, 5.4055369]),
        ] {
            for (i, (width, color)) in wave_pens(frame).into_iter().enumerate() {
                assert_eq!(color, [255, 105, 180, alpha[i]]);
                assert!((width - widths[i]).abs() < 1e-7);
            }
        }
    }

    #[test]
    fn glow_changes_the_inner_rim_below_the_regular_border() {
        let style = bubble();
        let size = style.physical_size();
        let base = style.draw(size, None);
        let lit = style.draw(size, Some(0));
        let dim = style.draw(size, Some(14));
        let x = size[0] / 2;
        // The outer pen reaches the tight 6 DIP corner but not the 18 DIP one.
        assert!(lit.pixels[0][0] > base.pixels[0][0]);
        assert_eq!(lit.pixels[size[0] - 1], rgba(style.colors[0]));
        assert_eq!(lit.pixels[x], base.pixels[x]);
        let rim = x + size[0];
        assert!(lit.pixels[rim][0] > dim.pixels[rim][0]);
        assert!(dim.pixels[rim][0] > base.pixels[rim][0]);
        assert_eq!(lit.pixels[x + 5 * size[0]], rgba(style.colors[1]));
    }

    #[test]
    fn only_partially_covered_corner_samples_may_round_differently_after_tiling() {
        fn sample(pos: usize, full: usize, compact: usize) -> usize {
            let side = (compact - 1) / 2;
            if pos < side || full == compact {
                pos
            } else if pos >= full - side {
                pos - (full - compact)
            } else {
                side
            }
        }
        for (scale, origin) in [(1., [0., 0.]), (1.25, [0.25, -0.25]), (1.5, [-0.5, 0.])] {
            let style = Panel {
                scale,
                origin,
                ..bubble()
            };
            let [w, h] = style.physical_size();
            let [tw, th] = style.tile_size([w, h]);
            let full = style.draw([w, h], Some(1));
            let tiles = style.draw([tw, th], Some(1));
            // Measure actual subpixel coverage, not just proximity to an edge.
            // A translated curve at a half-unit boundary of the 26.6 raster
            // grid can round the other way at fractional DPI.
            let dp = f64::from(scale);
            let start = P(origin[0].into(), origin[1].into()) * (1. / dp);
            let path = panel(
                start + P(0.5, 0.5),
                start
                    + P(
                        f64::from(style.size[0]) - 0.5,
                        f64::from(style.size[1]) - 0.5,
                    ),
                style.radii.map(f64::from),
            );
            let mut partial = vec![false; w * h];
            for pen in std::iter::once(1.).chain(wave_pens(1).map(|(width, _)| width)) {
                let mut mask = Surface::new(w, h, dp);
                mask.stroke(&path, pen, [255; 4]);
                for (aa, pixel) in partial.iter_mut().zip(mask.pixels) {
                    *aa |= (1..255).contains(&pixel[3]);
                }
            }
            for y in 0..h {
                for x in 0..w {
                    let p = sample(y, h, th) * tw + sample(x, w, tw);
                    let a = tiles.pixels[p];
                    let b = full.pixels[y * w + x];
                    if a == b {
                        continue;
                    }
                    let corner = match (x < w / 2, y < h / 2) {
                        (true, true) => 0,
                        (false, true) => 1,
                        (false, false) => 2,
                        (true, false) => 3,
                    };
                    let inset = x.min(w - 1 - x).max(y.min(h - 1 - y)) as f32;
                    assert!(
                        inset < (style.radii[corner] + 0.5) * scale,
                        "straight run at ({x},{y})"
                    );
                    assert!(partial[y * w + x], "non-AA sample at ({x},{y})");
                    assert!(
                        a.into_iter().zip(b).all(|(u, v)| u.abs_diff(v) <= 1),
                        "{scale}x ({x},{y})"
                    );
                }
            }
        }
    }

    #[test]
    fn resizing_reuses_static_tiles_without_losing_fractional_edges() {
        let cache = RefCell::new(ShapeCache::new());
        let panel = Panel {
            size: [880., 680.],
            scale: 1.5,
            ..bubble()
        };
        let initial = panel.image(None, &cache);
        assert!(initial.size().width < 100 && initial.size().height < 100);
        for delta in 1..300 {
            let resized = Panel {
                size: [880. + 2. * delta as f32, 680. + 2. * delta as f32],
                ..panel
            };
            assert_eq!(resized.image(None, &cache), initial);
        }
        Panel {
            size: [881., 680.],
            ..panel
        }
        .image(None, &cache);
        assert_eq!(cache.borrow().len(), 2);
    }

    #[test]
    fn long_playback_neither_allocates_full_height_nor_evicts_static_bubbles() {
        let cache = RefCell::new(ShapeCache::new());
        let original = bubble().image(None, &cache);
        let long = Panel {
            size: [640., 80_000.],
            scale: 1.5,
            ..bubble()
        };
        for i in 0..50 {
            let frame = long.image(Some(i), &cache).size();
            assert!((1..100).contains(&frame.width) && frame.height == frame.width);
        }
        assert_eq!(cache.borrow().len(), 1);
        assert_eq!(bubble().image(None, &cache), original);
    }

    #[test]
    fn square_and_curved_corners_can_share_one_panel() {
        let path = panel(P(0., 0.), P(80., 40.), [0., 6., 18., 18.]);
        let mut canvas = Surface::new(80, 40, 1.);
        canvas.fill(&path, 0., [255; 4]);
        assert_eq!(canvas.pixels[0], [255; 4]);
        assert_eq!(canvas.pixels[79], [0; 4]);
        assert_eq!(canvas.pixels[3 * 80 + 76], [255; 4]);
        assert_eq!(canvas.pixels[36 * 80 + 76], [0; 4]);
    }
}
