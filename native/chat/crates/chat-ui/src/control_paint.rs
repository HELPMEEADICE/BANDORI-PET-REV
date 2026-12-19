//! QSS-style plain rounded fills. Keep the fractional origin when a control
//! straddles two physical pixels, and blend over the surrounding opaque fill.
use crate::compact_paint::{raster::Surface, skin::rounded};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

fn rgba(c: Color) -> [u8; 4] {
    [c.red(), c.green(), c.blue(), c.alpha()]
}

pub fn install(paint: crate::ControlPaint<'_>) {
    paint.on_fill(|w, h, x, y, r, under, fill, edge, scale, inset| {
        let width = (w + x).round() as usize;
        let height = (h + y).round() as usize;
        if width == 0
            || height == 0
            || width.saturating_mul(height) > 1_000_000
            || under.alpha() != 255
            || !(0.5..=5.).contains(&scale)
        {
            return Image::default();
        }
        let mut target = Surface::new(width, height, 1.);
        let paper = rgba(under);
        target.pixels.fill(paper);
        // Apply the inset after allocating the outer widget bounds so the
        // first and last partial rows of a fractional stroke survive clipping.
        let (x, y, w, h) = (x + inset, y + inset, w - inset * 2., h - inset * 2.);
        target.fill(
            &rounded(x.into(), y.into(), w.into(), h.into(), r.into()),
            0.,
            rgba(fill),
        );
        if edge.alpha() > 0 && w > scale && h > scale {
            let shape = rounded(
                (x + scale * 0.5).into(),
                (y + scale * 0.5).into(),
                (w - scale).into(),
                (h - scale).into(),
                r.into(),
            );
            target.stroke(&shape, scale.into(), rgba(edge));
        }
        let mut buf = SharedPixelBuffer::<Rgba8Pixel>::new(width as u32, height as u32);
        for (p, out) in target
            .pixels
            .iter()
            .zip(buf.make_mut_bytes().as_chunks_mut::<4>().0.iter_mut())
        {
            if *p != paper {
                out.copy_from_slice(p);
            }
        }
        Image::from_rgba8(buf)
    });
}
