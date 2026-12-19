//! Compact window vector drawing hooks shared by all Slint hosts.
//! A Slint binding redraws the paths only after a relevant geometry, DPI,
//! colour or interaction change. Text, focus and pointer input stay in Slint.
pub(crate) mod raster;
pub(crate) mod skin;

use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

pub fn install(w: &crate::CompactWindow) {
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
