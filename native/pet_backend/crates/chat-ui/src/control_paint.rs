//! QSS-style plain rounded fills. Keep the fractional origin when a control
//! straddles two physical pixels, and blend over the surrounding opaque fill.
use crate::compact_paint::{raster::Surface, skin::rounded};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

fn rgba(c: Color) -> [u8; 4] {
    [c.red(), c.green(), c.blue(), c.alpha()]
}

pub fn install(paint: crate::ControlPaint<'_>) {
    paint.on_fill(|w, h, x, y, r, under, fill| {
        let width = (w + x).round() as usize;
        let height = (h + y).round() as usize;
        if width == 0
            || height == 0
            || width.saturating_mul(height) > 1_000_000
            || fill.alpha() != 255
            || under.alpha() != 255
        {
            return Image::default();
        }
        let mut target = Surface::new(width, height, 1.);
        let paper = rgba(under);
        target.pixels.fill(paper);
        target.fill(
            &rounded(x.into(), y.into(), w.into(), h.into(), r.into()),
            0.,
            rgba(fill),
        );
        let mut buf = SharedPixelBuffer::<Rgba8Pixel>::new(width as u32, height as u32);
        for (p, out) in target
            .pixels
            .iter()
            .zip(buf.make_mut_bytes().chunks_exact_mut(4))
        {
            if *p != paper {
                out.copy_from_slice(p);
            }
        }
        Image::from_rgba8(buf)
    });
}
