//! Renderer-independent paint primitives for Slint dialogs.
use crate::compact_paint::{raster::Surface, skin::rounded};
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
        || !(-0.5..=0.5).contains(&dx)
        || !(-0.5..=0.5).contains(&dy)
        || !radius.is_finite()
        || width * height > 16_777_216.
        || !(0.5..=16.).contains(&pen)
    {
        return Image::default();
    }
    // Slint computes shifts in logical f32 coordinates. Snap the edges
    // to the same 26.6 grid as the path renderer before rounding the far
    // boundary, to avoid losing the last row at half-pixel boundaries.
    let grid = |v: f32| (v * 64.).round() / 64.;
    let (width, height, dx, dy) = (grid(width), grid(height), grid(dx), grid(dy));
    let radius = (radius + if centered { pen / 2. } else { 0. }).clamp(0., width.min(height) / 2.);
    let w = (width + dx).round().max(1.) as u32;
    let h = (height + dy).round().max(1.) as u32;
    if !footer && edge == top && edge == bottom && width > pen && height > pen {
        let scale = f64::from(pen);
        let units = |pixels: f32| f64::from(pixels) / scale;
        let path = rounded(
            units(dx) + 0.5,
            units(dy) + 0.5,
            units(width) - 1.,
            units(height) - 1.,
            units(radius) - 0.5,
        );
        let color = |c: Color| [c.red(), c.green(), c.blue(), c.alpha()];
        let mut surface = Surface::new(w as usize, h as usize, scale);
        surface.fill(&path, 0., color(fill));
        if centered {
            surface.stroke(&path, 1., color(edge));
        } else {
            surface.frame(&path, color(edge));
        }
        return Image::from_rgba8_premultiplied(SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
            surface.pixels.as_flattened(),
            w,
            h,
        ));
    }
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
const PRECISION: u32 = 12;

fn smooth(line: &mut [u8], gain: i32) {
    // The fixed point recurrence can stop up to one step (1/gain)
    // below a constant signal. Preserve that level through both passes.
    let residual = ((1 << PRECISION) - 1) / gain;
    // Both ends are transparent. Start a new filter for each direction
    // so residual colour from the first pass cannot bleed back at the edge.
    let sweep = || {
        let mut state = 0;
        move |sample: &mut u8| {
            state += (gain * ((i32::from(*sample) << PRECISION) - state)) >> PRECISION;
            *sample = ((state + residual) >> PRECISION) as u8;
        }
    };
    line.iter_mut().for_each(sweep());
    line.iter_mut().rev().for_each(sweep());
}

fn mask(width: usize, height: usize, radius: f32, right: f32, bottom: f32) -> Vec<u8> {
    let w = width.div_ceil(2) + BLUR;
    let h = height.div_ceil(2) + BLUR;
    let mut mask = vec![0; w * h];
    // Integrate the coverage of each two-by-two pixel block over the
    // rounded frame, avoiding any dependence on the contents of a dialog.
    for y in (0..bottom.ceil() as usize).step_by(2) {
        for x in (0..right.ceil() as usize).step_by(2) {
            let mut coverage = 0.;
            for py in y..(y + 2) {
                for px in x..(x + 2) {
                    let inset = |i: usize, edge: f32| {
                        let p = i as f32 + 0.5;
                        (radius - p.min(edge - p)).max(0.)
                    };
                    let dx = inset(px, right);
                    let dy = inset(py, bottom);
                    coverage += (radius + 0.5 - dx.hypot(dy)).clamp(0., 1.);
                }
            }
            mask[((y + BLUR) / 2) * w + (x + BLUR) / 2] = (coverage * 255. / 4.).round() as u8;
        }
    }
    // The two-sided exponential kernel decays to two levels out of 255
    // across its radius. Keep the accumulator in fixed point to limit drift.
    let gain =
        ((1. - (2.0f64 / 255.).powf(2. / BLUR as f64)) * f64::from(1 << PRECISION)).round() as i32;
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

// Reconstruct pixel centres from a half-size image. With odd dimensions
// the source and output grids are not exactly two pixels apart.
fn samples(n: usize) -> Vec<(usize, usize, u32)> {
    (0..n)
        .map(|i| {
            let num = ((2 * i + 1) * (n / 2)).saturating_sub(n);
            let den = 2 * n;
            let a = (num / den).min(n / 2 - 1);
            (a, (a + 1).min(n / 2 - 1), ((num % den) * 256 / den) as u32)
        })
        .collect()
}

fn shadow(right: f32, bottom: f32, scale: f32) -> Image {
    let extent = |n: f32| n + (2 * BLUR) as f32;
    if !(1. ..=16384.).contains(&right)
        || !(1. ..=16384.).contains(&bottom)
        || !(0.25..=16.).contains(&scale)
        || extent(right) * extent(bottom) > 16_777_216.
    {
        return Image::default();
    }
    let offset = 10. * scale;
    let dy = offset - offset.round();
    let (width, height) = (right.round() as usize, (bottom + dy).round() as usize);
    // An unmatched trailing row includes the fractional shadow offset.
    let bottom = if height.is_multiple_of(2) {
        bottom
    } else {
        bottom + dy
    };
    let coverage = mask(width, height, 10. * scale, right, bottom);
    let (w, h) = (width + BLUR * 2, height + BLUR * 2);
    let stride = w.div_ceil(2);
    let mut pixels = SharedPixelBuffer::<Rgba8Pixel>::new(w as u32, h as u32);
    let horiz = samples(w);
    let mix = |a: u32, b: u32, f: u32| (a * (256 - f) + b * f) >> 8;
    for ((y0, y1, fy), row) in samples(h)
        .into_iter()
        .zip(pixels.make_mut_slice().chunks_exact_mut(w))
    {
        for (&(x0, x1, fx), out) in horiz.iter().zip(row) {
            let sample = |y: usize| {
                mix(
                    coverage[y * stride + x0].into(),
                    coverage[y * stride + x1].into(),
                    fx,
                )
            };
            let opacity = (mix(sample(y0), sample(y1), fy) * OPACITY + 127) / 255;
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
        let alpha = mask(width, height, 10., width as f32, height as f32);
        let w = width.div_ceil(2) + BLUR;
        let center = alpha.len() / w / 2 * w;
        let half = &alpha[center..center + w / 2];
        assert_eq!(half[0], 0);
        assert!(half.last().unwrap() > &240);
        assert!(half.windows(2).all(|p| p[1] >= p[0]));
        assert_eq!(shadow(0., 32., 1.).size().width, 0);
        assert_eq!(shadow(42., 32., f32::NAN).size().height, 0);
        assert_eq!(shadow(315., 127., 1.5).size().height, 247);
    }

    #[test]
    fn stroke_retains_fractional_pixel_coverage() {
        assert_eq!(coverage(1., 20., 10., 1.25), 0.75);
        assert_eq!(coverage(0., 0., 10., 1.25), 0.);
        assert_eq!(coverage(24., 16., 10., 1.25), 1.);
        assert!(coverage(4., 1., 10., 0.) > coverage(4., 1., 10., 0.75));
    }

    #[test]
    fn fractional_frame_includes_the_last_half_covered_pixel() {
        let fill = Color::from_rgb_u8(255, 255, 255);
        let edge = Color::from_rgb_u8(225, 225, 225);
        let rendered = frame(Frame {
            width: 80.25,
            height: 35.25 + f32::EPSILON * 64.,
            dx: 0.25,
            dy: 0.25 - f32::EPSILON * 128.,
            radius: 6.,
            pen: 1.25,
            fill,
            edge,
            top: edge,
            bottom: Color::from_rgb_u8(150, 150, 150),
            centered: false,
            footer: false,
        });
        assert_eq!(rendered.size().width, 81);
        assert_eq!(rendered.size().height, 36);
        let pixels = rendered.to_rgba8_premultiplied().unwrap();
        let alpha = pixels.as_slice()[35 * 81 + 40].a;
        assert!(alpha > 0 && alpha < 255);
    }

    #[test]
    fn odd_sizes_retain_fractional_edges_and_fit_the_original_grid() {
        let axis = samples(121);
        assert_eq!(axis.len(), 121);
        assert_eq!(axis.first().unwrap().0, 0);
        assert_eq!(axis.last().unwrap().1, 59);
        assert_eq!(shadow(41., 64.5, 1.25).size().height, 184);
        assert_ne!(mask(40, 64, 5., 40., 64.), mask(40, 64, 5., 40., 64.5));
    }
}
