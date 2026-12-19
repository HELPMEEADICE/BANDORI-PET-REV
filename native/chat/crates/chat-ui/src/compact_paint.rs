//! Compact window vector drawing hooks shared by all Slint hosts.
//! A Slint binding redraws the paths only after a relevant geometry, DPI,
//! colour or interaction change. Slint owns text layout, focus and input.
pub(crate) mod raster;
pub(crate) mod skin;

use raster::scale8;
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

pub fn install(w: &crate::CompactWindow) {
    w.on_composite(|canvas, body, x, y, hint, tx, ty| {
        if body.size().width == 0 && hint.size().width == 0 {
            return canvas;
        }
        let Some(mut pixels) = canvas.to_rgba8_premultiplied() else {
            return canvas;
        };
        composite(&mut pixels, &body, x, y, false);
        composite(&mut pixels, &hint, tx, ty, true);
        Image::from_rgba8_premultiplied(pixels)
    });
    w.on_paint_surface(
        |width,
         height,
         scale,
         speech,
         passive,
         tail,
         accent: Color,
         alpha,
         output,
         input,
         focus,
         hover,
         pressed,
         busy| {
            if width <= 0
                || height <= 0
                || width.saturating_mul(height) > 12_000_000
                || scale <= 0.0
                || width as f32 / scale < 120.0
            {
                return Image::default();
            }
            let skin = skin::Skin {
                speech,
                passive,
                tail: f64::from(tail),
                accent: [accent.red(), accent.green(), accent.blue(), 255],
                alpha: (alpha * 255.0).round() as u8,
                output: f64::from(output),
                input: f64::from(input),
                focus,
                hover,
                pressed,
                busy,
            };
            let canvas = skin.draw(width as usize, height as usize, f64::from(scale));
            let pixels = SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
                canvas.pixels.as_flattened(),
                width as u32,
                height as u32,
            );
            Image::from_rgba8_premultiplied(pixels)
        },
    );
}

// Blend glyphs against the actual panel. Splitting this over two Slint
// layers truncates both terms before addition on translucent backgrounds.
fn composite(
    canvas: &mut SharedPixelBuffer<Rgba8Pixel>,
    glyphs: &Image,
    x: i32,
    y: i32,
    hint: bool,
) {
    let Some(mask) = glyphs.to_rgba8() else {
        return;
    };
    let width = canvas.width() as usize;
    let height = canvas.height() as usize;
    if width == 0 || mask.width() == 0 {
        return;
    }
    let dst = canvas.make_mut_slice();
    for (i, row) in mask
        .as_slice()
        .chunks_exact(mask.width() as usize)
        .enumerate()
    {
        let j = (i as i32 + y) as usize;
        if j >= height {
            continue;
        }
        for (k, p) in row.iter().enumerate() {
            let l = (k as i32 + x) as usize;
            if p.a == 0 || l >= width {
                continue;
            }
            let d = &mut dst[j * width + l];
            let coverage = p.a;
            // On opaque surfaces DirectWrite has already blended subpixel ink.
            let opacity = if hint && d.a < 255 { 128 } else { 255 };
            let retained = 255 - scale8(coverage, opacity);
            let blend =
                |base: u8, ink: u8| scale8(base, retained) + scale8(coverage, scale8(ink, opacity));
            *d = Rgba8Pixel::new(
                blend(d.r, p.r),
                blend(d.g, p.g),
                blend(d.b, p.b),
                blend(d.a, 255),
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn translucent_ink_preserves_the_background_alpha_and_clips_the_overhang() {
        let mut canvas = SharedPixelBuffer::<Rgba8Pixel>::new(2, 1);
        canvas
            .make_mut_slice()
            .fill(Rgba8Pixel::new(130, 0, 45, 191));
        let mut mask = SharedPixelBuffer::<Rgba8Pixel>::new(2, 1);
        mask.make_mut_slice().fill(Rgba8Pixel::new(36, 36, 42, 26));
        let glyphs = Image::from_rgba8(mask);
        composite(&mut canvas, &glyphs, -1, 0, false);
        assert_eq!(canvas.as_slice()[0], Rgba8Pixel::new(121, 4, 44, 198));
        assert_eq!(canvas.as_slice()[1], Rgba8Pixel::new(130, 0, 45, 191));
    }
}
