//! Renderer-independent paint primitives for Slint dialogs.
use crate::DialogPaint;
use slint::{Image, Rgba8Pixel, SharedPixelBuffer};

pub fn install(p: DialogPaint<'_>) {
    p.on_shadow(shadow);
}

// MessageBoxBase uses a translucent black shadow, a 60-device-pixel blur
// and a mask with alpha 76. The blur runs in both directions at half size.
const BLUR: usize = 60;
const MASK: u32 = 76;
const OPACITY: u32 = 50;

fn smooth(line: &mut [u8], gain: i32) {
    let mut state = 0;
    // The fixed point recurrence can stop up to one step (1/gain)
    // below a constant signal. Preserve that level through both passes.
    let residual = ((1 << 12) - 1) / gain;
    let mut apply = |sample: &mut u8| {
        state += (gain * ((i32::from(*sample) << 10) - state)) >> 12;
        *sample = ((state + residual) >> 10) as u8;
    };
    line.iter_mut().for_each(&mut apply);
    line.iter_mut().rev().skip(1).for_each(apply);
}

fn mask(width: usize, height: usize, radius: f32) -> Vec<u8> {
    let w = width.div_ceil(2) + BLUR;
    let h = height.div_ceil(2) + BLUR;
    let mut mask = vec![0; w * h];
    // Integrate the coverage of each two-by-two pixel block over the
    // rounded frame, avoiding any dependence on the contents of a dialog.
    for y in (0..height).step_by(2) {
        for x in (0..width).step_by(2) {
            let mut coverage = 0.;
            for py in y..(y + 2).min(height) {
                for px in x..(x + 2).min(width) {
                    let dx = (radius - (px.min(width - 1 - px) as f32 + 0.5)).max(0.);
                    let dy = (radius - (py.min(height - 1 - py) as f32 + 0.5)).max(0.);
                    coverage += (radius + 0.5 - dx.hypot(dy)).clamp(0., 1.);
                }
            }
            mask[((y + BLUR) / 2) * w + (x + BLUR) / 2] = (coverage * 255. / 4.).round() as u8;
        }
    }
    // The two-sided exponential kernel decays to two levels out of 255
    // across its radius. Keep the accumulator in fixed point to limit drift.
    let gain = ((1. - (2.0f64 / 255.).powf(2. / BLUR as f64)) * 4096.).round() as i32;
    for row in mask.chunks_exact_mut(w) {
        smooth(row, gain);
    }
    let mut column = vec![0; h];
    for x in 0..w {
        for (p, row) in column.iter_mut().zip(mask.chunks_exact(w).rev()) {
            *p = row[x];
        }
        smooth(&mut column, gain);
        for (&p, row) in column.iter().zip(mask.chunks_exact_mut(w).rev()) {
            row[x] = p;
        }
    }
    mask
}

fn shadow(width: i32, height: i32, scale: f32) -> Image {
    let extent = |n: i32| i64::from(n) + (2 * BLUR) as i64;
    if width <= 0 || height <= 0 || extent(width) * extent(height) > 16_777_216 {
        return Image::default();
    }
    let (width, height) = (width as usize, height as usize);
    let coverage = mask(width, height, 10. * scale);
    let (w, h) = (width + BLUR * 2, height + BLUR * 2);
    let stride = w.div_ceil(2);
    let mut pixels = SharedPixelBuffer::<Rgba8Pixel>::new(w as u32, h as u32);
    let neighbor = |i: usize, len: usize| {
        if i % 2 == 0 {
            (i / 2).saturating_sub(1)
        } else {
            ((i / 2) + 1).min(len - 1)
        }
    };
    for (y, row) in pixels.make_mut_slice().chunks_exact_mut(w).enumerate() {
        let y0 = y / 2 * stride;
        let y1 = neighbor(y, h.div_ceil(2)) * stride;
        for (x, out) in row.iter_mut().enumerate() {
            let nx = neighbor(x, stride);
            let sample = |start: usize| {
                (3 * u32::from(coverage[start + x / 2]) + u32::from(coverage[start + nx])) / 4
            };
            let opacity = ((sample(y0) * 3 + sample(y1)) / 4 * OPACITY + 127) / 255;
            // The software renderer rounds alpha over a mask upward, while
            // QPainter rounds to nearest. Convert between the two conventions.
            let delta = ((255 - MASK) * opacity + 127) / 255;
            out.a = (delta * 255 / (255 - MASK)) as u8;
        }
    }
    Image::from_rgba8_premultiplied(pixels)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shadow_fades_outside_the_frame() {
        let width = 276;
        let height = 145;
        let alpha = mask(width, height, 10.);
        let w = width.div_ceil(2) + BLUR;
        let center = alpha.len() / w / 2 * w;
        let half = &alpha[center..center + w / 2];
        assert_eq!(half[0], 0);
        assert!(half.last().unwrap() > &240);
        assert!(half.windows(2).all(|p| p[1] >= p[0]));
        assert_eq!(shadow(0, 32, 1.).size().width, 0);
        assert_eq!(shadow(315, 127, 1.5).size().height, 247);
    }
}
