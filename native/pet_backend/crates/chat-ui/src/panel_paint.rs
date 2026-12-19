//! Vector drawing hooks for chat message panels.
use crate::compact_paint::raster::{Path, Point as P, Surface};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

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
    p.on_panel(
        |w, h, scale, dx, dy, tl, tr, br, bl, thickness, paper, fill, edge| {
            let width = (w * scale + dx).round() as usize;
            let height = (h * scale + dy).round() as usize;
            // Very tall histories retain a Slint vector fallback.
            if width == 0 || height == 0 || width.saturating_mul(height) > 2_000_000 || scale <= 0.0
            {
                return Image::default();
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
            Image::from_rgba8_premultiplied(pixels)
        },
    );
}
