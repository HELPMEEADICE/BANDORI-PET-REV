//! The QPainter equivalents are small, cached, premultiplied vector layers.
use super::render::Item;
use tiny_skia::{
    Color, FillRule, GradientStop, Paint, Path, PathBuilder, Pixmap, Point, RadialGradient, Rect,
    Shader, SpreadMode, Stroke, Transform,
};

type Rgb = [u8; 3];
fn shade(rgb: Rgb, factor: f32) -> Rgb {
    // QColor::lighter scales HSV value, spending any overflow on reducing saturation.
    let v = *rgb.iter().max().unwrap() as f32;
    let min = *rgb.iter().min().unwrap() as f32;
    let next = (factor * v).min(255.);
    let sat = if v == 0. { 0. } else { (v - min) / v };
    let new_sat = (sat - (v * factor - 255.).max(0.) / 255.).max(0.);
    rgb.map(|c| {
        let frac = if min == v {
            0.
        } else {
            (v - c as f32) / (v - min)
        };
        (next * (1. - frac * new_sat)).round() as u8
    })
}
fn solid([r, g, b]: Rgb, alpha: u8) -> Color {
    Color::from_rgba8(r, g, b, alpha)
}
fn radial(y: f32, r: f32, mid: f32, stops: [Rgb; 3]) -> Shader<'static> {
    let center = Point::from_xy(40., y);
    RadialGradient::new(
        center,
        0.,
        center,
        r,
        [0., mid, 1.]
            .into_iter()
            .zip(stops)
            .map(|(pos, rgb)| GradientStop::new(pos, solid(rgb, 255)))
            .collect(),
        SpreadMode::Pad,
        Transform::identity(),
    )
    .unwrap()
}
fn circle(radius: f32, y: f32) -> Path {
    PathBuilder::from_circle(40., y, radius).unwrap()
}
fn layer(p: &mut Pixmap, offset: [i8; 2], path: Path, shader: Shader<'_>, width: f32) {
    let transform = Transform::from_scale(p.width() as f32 / 80., p.height() as f32 / 80.)
        .post_translate(offset[0] as f32 / 4., offset[1] as f32 / 4.);
    let paint = Paint {
        shader,
        anti_alias: true,
        ..Default::default()
    };
    if width > 0. {
        p.stroke_path(
            &path,
            &paint,
            &Stroke {
                width,
                ..Default::default()
            },
            transform,
            None,
        );
    } else {
        p.fill_path(&path, &paint, FillRule::Winding, transform, None);
    }
}
pub fn button(item: &Item, hover: bool, size: u32, offset: [i8; 2]) -> Pixmap {
    let mut p = Pixmap::new(size, size).unwrap();
    let base = if !item.enabled {
        [120; 3]
    } else if hover {
        shade(item.color, 1.3)
    } else {
        item.color
    };
    layer(
        &mut p,
        offset,
        circle(36., 42.),
        Shader::SolidColor(solid([0; 3], if item.enabled { 34 } else { 18 })),
        0.,
    );
    layer(
        &mut p,
        offset,
        circle(36., 40.),
        radial(
            29.2,
            43.2,
            0.62,
            [shade(base, 1.62), base, shade(base, 1. / 1.16)],
        ),
        0.,
    );
    layer(
        &mut p,
        offset,
        circle(35., 40.),
        Shader::SolidColor(solid([255; 3], if item.enabled { 92 } else { 42 })),
        1.4,
    );
    let shine = PathBuilder::from_oval(Rect::from_xywh(17., 17., 46., 30.).unwrap()).unwrap();
    layer(
        &mut p,
        offset,
        shine,
        Shader::SolidColor(solid([255; 3], if hover && item.enabled { 46 } else { 22 })),
        0.,
    );
    p
}
pub fn center(radius: f32, hover: bool, size: u32, offset: [i8; 2]) -> Pixmap {
    let mut p = Pixmap::new(size, size).unwrap();
    let base = if hover { [58; 3] } else { [42; 3] };
    layer(
        &mut p,
        offset,
        circle(radius, 40.),
        radial(
            40. - 0.2 * radius,
            1.2 * radius,
            0.7,
            [shade(base, 1.4), base, shade(base, 1. / 1.4)],
        ),
        0.,
    );
    layer(
        &mut p,
        offset,
        circle(radius, 40.),
        Shader::SolidColor(solid([85; 3], 255)),
        2.,
    );
    p
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn hsv_overflow_desaturates() {
        assert_eq!(shade([138, 43, 226], 1.62), [209, 160, 255]);
        assert_eq!(shade([220, 50, 120], 1.3), [255, 89, 157]);
        assert_eq!(shade([30, 144, 255], 1.62), [188, 222, 255]);
    }
}
