//! Rounded attachment preview frame and remove affordance. The thumbnail
//! stays in Slint; the transparent opening here avoids reading back or
//! copying full-size attachment images on every hover.
use crate::compact_paint::{
    raster::{Point as P, Surface},
    skin::rounded,
};
use slint::{Image, Rgba8Pixel, SharedPixelBuffer};

fn remove(canvas: &mut Surface, p: P, dark: bool, state: i32) {
    let bg = match (dark, state) {
        (true, 2) => [37, 42, 51, 255],
        (false, 2) => [17, 18, 20, 255],
        (true, 1) => [74, 82, 97, 255],
        (false, 1) => [52, 55, 59, 255],
        (true, _) => [52, 58, 70, 255],
        (false, _) => [32, 33, 36, 255],
    };
    let edge = if dark { [75, 83, 99, 255] } else { [255; 4] };
    let ring = rounded(p.0 + 0.5, p.1 + 0.5, 19., 19., 9.5);
    canvas.fill(&ring, 0., bg);
    canvas.stroke(&ring, 1., edge);
    for (x0, x1) in [(7., 13.), (13., 7.)] {
        let mut pen = kurbo::BezPath::new();
        pen.move_to((p.0 + x0, p.1 + 7.));
        pen.line_to((p.0 + x1, p.1 + 13.));
        let path = kurbo::stroke(pen, &kurbo::Stroke::new(1.6), &Default::default(), 0.02);
        super::paint(canvas, &path, 1, [255; 4]);
    }
}

fn draw(
    (width, height): (f32, f32),
    scale: f32,
    dx: f32,
    dy: f32,
    dark: bool,
    photo: bool,
    state: i32,
) -> Image {
    let w = (width * scale + dx).round() as usize;
    let h = (height * scale + dy).round() as usize;
    if w == 0 || h == 0 || w.saturating_mul(h) > 1_000_000 || scale <= 0. {
        return Image::default();
    }
    let (width, height, scale) = (f64::from(width), f64::from(height), f64::from(scale));
    let P(x, y) = P(f64::from(dx), f64::from(dy)) * (1. / scale);
    let paper = if dark { [24, 28, 37, 255] } else { [255; 4] };
    let bg = if dark { [32, 36, 45, 255] } else { [255; 4] };
    let edge = if dark {
        [58, 65, 80, 255]
    } else {
        [223, 227, 234, 255]
    };
    let mut canvas = Surface::new(w, h, scale);
    let card = rounded(x + 0.5, y + 0.5, width - 1., height - 1., 11.);
    canvas.pixels.fill(paper);
    canvas.fill(&card, 0., bg);
    if photo {
        let mut mask = Surface::new(w, h, scale);
        mask.fill(
            &rounded(x + 1.5, y + 1.5, width - 3., height - 3., 10.),
            0.,
            [255; 4],
        );
        for (pixel, cut) in canvas.pixels.iter_mut().zip(mask.pixels) {
            let alpha = 255 - u16::from(cut[3]);
            *pixel = pixel.map(|v| ((u16::from(v) * alpha + 127) / 255) as u8);
        }
    } else {
        let muted = if dark {
            [169, 176, 195, 255]
        } else {
            [112, 117, 125, 255]
        };
        let inset = if dark {
            [41, 46, 57, 255]
        } else {
            [244, 245, 247, 255]
        };
        canvas.fill(&rounded(x + 8., y + 8., 42., 48., 9.), 0., inset);
        canvas.stroke(&rounded(x + 19., y + 18., 18., 23., 3.), 1.7, muted);
        for (row, length) in [(26., 9.), (32., 7.)] {
            canvas.fill(
                &rounded(x + 23.15, y + row - 0.85, length + 1.7, 1.7, 0.),
                0.,
                muted,
            );
        }
    }
    canvas.stroke(&card, 1., edge);
    remove(&mut canvas, P(x + width - 23., y + 3.), dark, state);
    Image::from_rgba8_premultiplied(SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
        canvas.pixels.as_flattened(),
        w as u32,
        h as u32,
    ))
}

pub(super) fn install(paint: &crate::ControlPaint<'_>) {
    paint.on_attachment(|w, h, scale, dx, dy, dark, photo, state| {
        draw((w, h), scale, dx, dy, dark, photo, state)
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn photo_frame_preserves_the_underlying_thumbnail() {
        for scale in [1., 1.25, 1.5] {
            for dark in [true, false] {
                let photo = draw((64., 64.), scale, -0.25, 0., dark, true, 0);
                let pixels = photo.to_rgba8_premultiplied().unwrap();
                let size = (64. * scale) as usize;
                assert_eq!(pixels.as_slice().len(), size * size);
                assert_eq!(pixels.as_slice()[size / 2 * size + size / 2].a, 0);
                assert_eq!(pixels.as_slice()[0].a, 255);
            }
        }
    }

    #[test]
    fn file_cards_remain_opaque_when_remove_is_hovered() {
        let card = draw((190., 64.), 1., 0., 0., true, false, 1);
        let data = card.to_rgba8_premultiplied().unwrap();
        assert!(data.as_slice().iter().all(|p| p.a == 255));
    }
}
