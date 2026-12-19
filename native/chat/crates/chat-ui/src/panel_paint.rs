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

pub fn install(p: crate::PanelPaint<'_>) {
    // During a scroll only the fractional part of the device origin can
    // change edge coverage. Reuse those phases across matching bubbles.
    // The cache is window-local and holds no text or attachment data.
    let shapes = RefCell::new(VecDeque::<(PanelKey, usize, Image)>::new());
    p.on_panel(
        move |w, h, scale, dx, dy, tl, tr, br, bl, thickness, paper, fill, edge| {
            let width = (w * scale + dx).round() as usize;
            let height = (h * scale + dy).round() as usize;
            // Very tall histories retain a Slint vector fallback.
            if width == 0
                || height == 0
                || width.saturating_mul(height) > PIXEL_LIMIT
                || scale <= 0.0
            {
                return Image::default();
            }
            let key = (
                [w, h, scale, dx, dy, tl, tr, br, bl, thickness].map(f32::to_bits),
                [paper, fill, edge].map(|color| color.as_argb_encoded()),
            );
            let mut cached = shapes.borrow_mut();
            if let Some((_, _, image)) = cached.iter().find(|(item, _, _)| *item == key) {
                return image.clone();
            }
            let scale = f64::from(scale);
            let origin = P(dx.into(), dy.into()) * (1. / scale);
            let inset = f64::from(thickness) * 0.5;
            let path = panel(
                origin + P(inset, inset),
                origin + P(f64::from(w) - inset, f64::from(h) - inset),
                [tl, tr, br, bl].map(f64::from),
            );
            let mut canvas = Surface::new(width, height, scale);
            if paper.alpha() == 255 {
                canvas.pixels.fill(rgba(paper));
            }
            canvas.fill(&path, 0., rgba(fill));
            if edge.alpha() > 0 {
                canvas.stroke(&path, thickness.into(), rgba(edge));
            }
            let pixels = SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
                canvas.pixels.as_flattened(),
                width as u32,
                height as u32,
            );
            let image = Image::from_rgba8_premultiplied(pixels);
            cached.push_back((key, width * height, image.clone()));
            while cached.len() > 48
                || cached.iter().map(|(_, size, _)| size).sum::<usize>() > PIXEL_LIMIT
            {
                cached.pop_front();
            }
            image
        },
    );
}

#[cfg(test)]
mod tests {
    use super::*;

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
