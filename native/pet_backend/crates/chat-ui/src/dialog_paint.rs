//! Renderer-independent paint primitives for Slint dialogs.
use crate::DialogPaint;
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};

pub fn install(p: DialogPaint<'_>) {
    p.on_shadow(shadow);
    p.on_frame(
        |width, height, dx, dy, radius, pen, fill, edge, top, bottom, centered, footer| {
            frame(Frame {
                width,
                height,
                dx,
                dy,
                radius,
                pen,
                fill,
                edge,
                top,
                bottom,
                centered,
                footer,
            })
        },
    );
}

struct Frame {
    width: f32,
    height: f32,
    dx: f32,
    dy: f32,
    radius: f32,
    pen: f32,
    fill: Color,
    edge: Color,
    top: Color,
    bottom: Color,
    centered: bool,
    footer: bool,
}

// Pixel coverage of a rounded rectangle inset by 'padding'. The straight
// edges are exact. Only the four corners need numerical integration.
fn coverage(x: f32, y: f32, radius: f32, padding: f32) -> f32 {
    if x >= radius || y >= radius {
        return (1. + x.min(y) - padding).clamp(0., 1.);
    }
    let r = (radius - padding).max(0.);
    let mut area = 0.;
    const N: usize = 16;
    for sample in 0..N {
        let dy = (radius - (y + (sample as f32 + 0.5) / N as f32)).max(0.);
        if dy <= r {
            let minimum = radius - (r * r - dy * dy).sqrt();
            area += (1. + x - minimum).clamp(0., 1.);
        }
    }
    area / N as f32
}

// The picker, sidebar and history use an inset stylesheet border. A tooltip
// uses a path drawn through the middle of its stroke. As with QPainter,
// paint the fill through the stroke centre before painting the outline.
fn frame(style: Frame) -> Image {
    let Frame {
        width,
        height,
        dx,
        dy,
        radius,
        pen,
        fill,
        edge,
        top,
        bottom,
        centered,
        footer,
    } = style;
    if !(1. ..=16384.).contains(&width)
        || !(1. ..=16384.).contains(&height)
        || width * height > 16_777_216.
        || !(0. ..=16.).contains(&pen)
    {
        return Image::default();
    }
    let radius = (radius + if centered { pen / 2. } else { 0. }).clamp(0., width.min(height) / 2.);
    let w = (width + dx).round().max(1.) as u32;
    let h = (height + dy).round().max(1.) as u32;
    let mut pixels = SharedPixelBuffer::<Rgba8Pixel>::new(w, h);
    let opaque = Rgba8Pixel {
        r: fill.red(),
        g: fill.green(),
        b: fill.blue(),
        a: 255,
    };
    let alpha = |frac: f32| ((frac * if centered { 256. } else { 255. }) as u32).min(255);
    for (j, row) in pixels
        .make_mut_slice()
        .chunks_exact_mut(w as usize)
        .enumerate()
    {
        let v = j as f32 - dy;
        let y = v.min(height - 1. - v);
        let radius = if footer && v < height / 2. {
            0.
        } else {
            radius
        };
        for (i, p) in row.iter_mut().enumerate() {
            let u = i as f32 - dx;
            let x = u.min(width - 1. - u);
            if x.min(y) >= radius.max(pen) {
                *p = opaque;
                continue;
            }
            let edge = if x < y {
                edge
            } else if v < height / 2. {
                top
            } else {
                bottom
            };
            let outer = coverage(x, y, radius, 0.);
            let (outline, background) = if footer && edge == fill {
                (0, alpha(outer))
            } else {
                (
                    alpha(outer - coverage(x, y, radius, pen)),
                    alpha(coverage(x, y, radius, pen / 2.)),
                )
            };
            let mul = |a: u32, b: u32| (a * b + 127) / 255;
            let channel = |fg: u8, bg: u8| {
                (mul(fg.into(), outline) + mul(mul(bg.into(), background), 255 - outline)) as u8
            };
            p.r = channel(edge.red(), fill.red());
            p.g = channel(edge.green(), fill.green());
            p.b = channel(edge.blue(), fill.blue());
            p.a = (outline + mul(background, 255 - outline)) as u8;
        }
    }
    Image::from_rgba8_premultiplied(pixels)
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

    #[test]
    fn stroke_retains_fractional_pixel_coverage() {
        assert_eq!(coverage(1., 20., 10., 1.25), 0.75);
        assert_eq!(coverage(0., 0., 10., 1.25), 0.);
        assert_eq!(coverage(24., 16., 10., 1.25), 1.);
        assert!(coverage(4., 1., 10., 0.) > coverage(4., 1., 10., 0.75));
    }
}
