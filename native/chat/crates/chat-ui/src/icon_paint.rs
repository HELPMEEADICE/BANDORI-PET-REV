//! Rasterize the bundled button icons at their requested physical size.
//! Qt renders an icon into an integral pixmap before placing it on the control.
use crate::compact_paint::raster::{Path, Point as P, Surface};
use kurbo::{Affine, BezPath, PathEl, Stroke};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};
use std::sync::OnceLock;

mod attachment;

fn rgba(c: Color) -> [u8; 4] {
    [c.red(), c.green(), c.blue(), c.alpha()]
}

// These are fixed, single-colour bundled assets. No file paths or SVG
// resources from messages or extensions are resolved by this parser.
const ICONS: &[(&str, &str)] = &[
    ("add", include_str!("../icons/Add.svg")),
    ("close", include_str!("../icons/Close.svg")),
    ("back", include_str!("../icons/CareLeftSolid.svg")),
    ("menu", include_str!("../icons/Menu.svg")),
    ("send", include_str!("../icons/Send.svg")),
    ("mic", include_str!("../icons/Microphone.svg")),
    ("edit", include_str!("../icons/Edit.svg")),
    ("pin", include_str!("../icons/Pin.svg")),
    ("unpin", include_str!("../icons/Unpin.svg")),
    ("check", include_str!("../icons/AcceptMedium.svg")),
    ("delete", include_str!("../icons/Delete.svg")),
    ("history", include_str!("../icons/History.svg")),
    ("photo", include_str!("../icons/Photo.svg")),
    ("reset", include_str!("../icons/Return.svg")),
];

fn outline(data: &str) -> Option<BezPath> {
    let doc = roxmltree::Document::parse(data).ok()?;
    let svg = doc.root_element();
    let view = svg
        .attribute("viewBox")?
        .parse::<svgtypes::ViewBox>()
        .ok()?;
    let units = Affine::scale_non_uniform(view.w.recip(), view.h.recip())
        * Affine::translate((-view.x, -view.y));
    let mut result = BezPath::new();
    for node in svg.descendants().filter(|n| n.has_tag_name("path")) {
        let t = node
            .attribute("transform")
            .map(str::parse::<svgtypes::Transform>)
            .transpose()
            .ok()?
            .unwrap_or_default();
        let path = BezPath::from_svg(node.attribute("d")?).ok()?;
        let map = units * Affine::new([t.a, t.b, t.c, t.d, t.e, t.f]);
        result.extend(map * path);
    }
    (!result.is_empty()).then_some(result)
}

fn glyph(name: &str) -> Option<&'static BezPath> {
    static PATHS: OnceLock<Vec<(&str, BezPath)>> = OnceLock::new();
    let paths = PATHS.get_or_init(|| {
        let mut icons: Vec<_> = ICONS.iter().filter_map(|&(k, svg)| Some((k, outline(svg)?))).collect();
        // The paperclip in the desktop UI is a 3.8px round-capped pen
        // drawing on a 48px transparent pixmap.
        if let Ok(clip) = BezPath::from_svg(
            "M29 15V31C29 37 25 41 19 41C13 41 9 37 9 31V18C9 10 15 5 22 5C30 5 35 11 35 18V31C35 41 28 46 19 46C10 46 3 40 3 31V19",
        ) {
            let stroke = kurbo::stroke(clip, &Stroke::new(3.8), &Default::default(), 0.025);
            icons.push(("clip", Affine::scale(1. / 48.) * stroke));
        }
        icons
    });
    paths
        .iter()
        .find(|(id, _)| *id == name)
        .map(|(_, path)| path)
}

fn paint(target: &mut Surface, glyph: &BezPath, size: usize, ink: [u8; 4]) {
    let pos = |v: kurbo::Point| P(v.x, v.y) * size as f64;
    let mut start = P::default();
    let mut cursor = start;
    let mut path = Path::start(start);
    // Accumulate contours together so holes retain their signed winding.
    for step in glyph.iter() {
        match step {
            PathEl::MoveTo(p) => {
                path.line(start);
                target.add(&path, 0.);
                start = pos(p);
                cursor = start;
                path = Path::start(start);
            }
            PathEl::LineTo(p) => {
                cursor = pos(p);
                path.line(cursor);
            }
            PathEl::QuadTo(q, p) => {
                let (q, p) = (pos(q), pos(p));
                path.curve((cursor + q * 2.) * (1. / 3.), (p + q * 2.) * (1. / 3.), p);
                cursor = p;
            }
            PathEl::CurveTo(a, b, p) => {
                cursor = pos(p);
                path.curve(pos(a), pos(b), cursor);
            }
            PathEl::ClosePath => {
                cursor = start;
                path.line(start);
            }
        }
    }
    path.line(start);
    target.add(&path, 0.);
    target.paint(ink);
}

// Unlike the SVGs the attachment glyph is a pixmap. Downsample the
// premultiplied pixels by the area of each overlapping source pixel.
fn paperclip(target: &mut Surface, path: &BezPath, size: usize, fg: Color) {
    const SIDE: usize = 48;
    let mut src = Surface::new(SIDE, SIDE, 1.);
    paint(&mut src, path, SIDE, rgba(fg));
    let overlap =
        |dst: usize, p: usize| ((dst + 1) * SIDE).min((p + 1) * size) - (dst * SIDE).max(p * size);
    let span = |v: usize| v * SIDE / size..((v + 1) * SIDE).div_ceil(size);
    for (i, pixel) in target.pixels.iter_mut().enumerate() {
        let (x, y) = (i % size, i / size);
        let mut sum = [0usize; 4];
        for b in span(y) {
            for a in span(x) {
                let area = overlap(x, a) * overlap(y, b);
                for (c, v) in sum.iter_mut().zip(src.pixels[b * SIDE + a]) {
                    *c += area * usize::from(v);
                }
            }
        }
        let src = sum.map(|x| x / (SIDE * SIDE));
        for (v, c) in pixel.iter_mut().zip(src) {
            *v = (c + (usize::from(*v) * (255 - src[3]) + 127) / 255) as u8;
        }
    }
}

fn render(name: &str, size: i32, fg: Color, bg: Color) -> Option<Image> {
    if !(1..=256).contains(&size) {
        return None;
    }
    let glyph = glyph(name)?;
    let size = size as usize;
    let mut target = Surface::new(size, size, 1.);
    if bg.alpha() == 255 {
        target.pixels.fill(rgba(bg));
    }
    if name == "clip" && size < 48 {
        paperclip(&mut target, glyph, size, fg);
    } else {
        paint(&mut target, glyph, size, rgba(fg));
    }
    let pixels = SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
        target.pixels.as_flattened(),
        size as u32,
        size as u32,
    );
    Some(Image::from_rgba8_premultiplied(pixels))
}

pub fn install(paint: crate::ControlPaint<'_>) {
    attachment::install(&paint);
    paint.on_icon(|name, size, fg, bg| render(name.as_str(), size, fg, bg).unwrap_or_default());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bundled_controls_have_visible_paint_and_transparent_corners() {
        for name in ICONS.iter().map(|&(name, _)| name).chain(["clip"]) {
            for size in [16, 20, 22, 24, 28, 33] {
                let mut target = Surface::new(size, size, 1.);
                paint(&mut target, glyph(name).expect(name), size, [255; 4]);
                let ink = target.pixels.iter().filter(|p| p[3] > 0).count();
                assert!(ink > 0 && ink < size * size, "{name} at {size}px");
            }
        }
    }

    #[test]
    fn downsampled_clip_keeps_its_colour_premultiplied() {
        let clip = glyph("clip").unwrap();
        for side in [16, 22, 28, 33, 47] {
            let mut target = Surface::new(side, side, 1.);
            paperclip(&mut target, clip, side, Color::from_rgb_u8(238, 242, 255));
            assert!(target.pixels.iter().any(|p| p[3] > 0));
            assert!(target
                .pixels
                .iter()
                .all(|p| p[..3].iter().all(|&c| c <= p[3])));
        }
    }

    #[test]
    fn unknown_assets_and_oversized_icons_are_ignored() {
        let white = Color::from_rgb_u8(255, 255, 255);
        assert!(render("external", 16, white, white).is_none());
        assert!(render("close", 10000, white, white).is_none());
    }
}
