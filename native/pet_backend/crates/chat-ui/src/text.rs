//! DirectWrite text for the Win32 host. Slint still owns layout, accessibility,
//! input, and shaping for strings outside the simple Latin/Han run model.
use crate::{TextPaint, TextSpec};
use slint::{Image, Rgba8Pixel, SharedPixelBuffer};
use std::mem::ManuallyDrop;
use windows::{
    core::{w, BOOL},
    Win32::Graphics::DirectWrite::*,
};

pub fn install(paint: TextPaint<'_>) {
    let engine = Engine::new();
    paint.on_raster(move |spec| {
        engine
            .as_ref()
            .and_then(|e| e.render(&spec))
            .unwrap_or_default()
    });
}

struct Engine {
    factory: IDWriteFactory,
    families: [IDWriteFontFamily; 2],
}

#[derive(Clone, Copy)]
struct Glyph {
    break_after: bool,
    index: u16,
    family: usize,
    width: f32,
}

impl Engine {
    fn new() -> Option<Self> {
        // SAFETY: the shared factory owns its font collection. Its COM wrappers
        // stay on the UI thread, including when the callback is dropped.
        unsafe {
            let factory: IDWriteFactory = DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED).ok()?;
            let mut fonts = None;
            factory.GetSystemFontCollection(&mut fonts, false).ok()?;
            let collection = fonts?;
            let family = |name| {
                let mut index = 0;
                let mut found = BOOL::default();
                collection
                    .FindFamilyName(name, &mut index, &mut found)
                    .ok()?;
                if !found.as_bool() {
                    return None;
                }
                collection.GetFontFamily(index).ok()
            };
            Some(Self {
                factory,
                families: [family(w!("Segoe UI"))?, family(w!("Microsoft YaHei UI"))?],
            })
        }
    }

    fn render(&self, s: &TextSpec) -> Option<Image> {
        if s.w <= 0
            || s.h <= 0
            || s.w.checked_mul(s.h)? > 2_000_000
            || s.paper.alpha() == 0
            || s.value.len() > 8192
            || !(1.0..=72.).contains(&s.size)
            || !(0.5..=5.).contains(&s.scale)
        {
            return None;
        }
        let weight = DWRITE_FONT_WEIGHT(if s.weight <= 0 { 400 } else { s.weight });
        let font = |f: &IDWriteFontFamily| unsafe {
            f.GetFirstMatchingFont(weight, DWRITE_FONT_STRETCH_NORMAL, DWRITE_FONT_STYLE_NORMAL)
                .ok()?
                .CreateFontFace()
                .ok()
        };
        let fonts = [font(&self.families[0])?, font(&self.families[1])?];
        let glyph = |ch: char| -> Option<Glyph> {
            let family = match ch as u32 {
                32..=126 | 0xa0..=0xff | 0x2010..=0x2026 => 0,
                0x3000..=0x303f | 0x3400..=0x9fff | 0xff01..=0xff5e => 1,
                _ => return None,
            };
            let face = &fonts[family];
            let mut index = 0;
            let mut m = DWRITE_GLYPH_METRICS::default();
            let mut fm = DWRITE_FONT_METRICS::default();
            // SAFETY: all input and output buffers hold exactly one element.
            unsafe {
                face.GetGlyphIndices(&(ch as u32), 1, &mut index).ok()?;
                if index == 0 {
                    return None;
                }
                face.GetMetrics(&mut fm);
                if s.scale == 1. {
                    face.GetGdiCompatibleGlyphMetrics(
                        s.size, 1., None, false, &index, 1, &mut m, false,
                    )
                    .ok()?;
                } else {
                    face.GetDesignGlyphMetrics(&index, 1, &mut m, false).ok()?;
                }
            }
            let advance = m.advanceWidth as f32 * s.size / fm.designUnitsPerEm as f32;
            Some(Glyph {
                index,
                family,
                break_after: family == 1 || matches!(ch, ' ' | '/' | '-'),
                width: if s.scale == 1. {
                    advance.round()
                } else {
                    (advance * 64.).floor() / 64.
                },
            })
        };
        let available = (s.w as f32 / s.scale).round();
        let mut lines = Vec::new();
        for line in s.value.split('\n') {
            let mut row = Vec::new();
            let mut width = 0.;
            for ch in line.chars() {
                let g = glyph(ch)?;
                if width + g.width > available {
                    if s.elide {
                        let dots = glyph('…')?;
                        while width + dots.width > available {
                            let last: Glyph = row.pop()?;
                            width -= last.width;
                        }
                        row.push(dots);
                        width += dots.width;
                        break;
                    }
                    if s.multiline {
                        let limit = if g.family == 1 {
                            row.len()
                        } else {
                            row.iter()
                                .rposition(|g| g.break_after)
                                .map_or(row.len(), |i| i + 1)
                        };
                        if limit == 0 {
                            return None;
                        }
                        let tail = row.split_off(limit);
                        let rest = tail.iter().map(|g| g.width).sum::<f32>();
                        lines.push((row, width - rest));
                        row = tail;
                        width = rest;
                    }
                }
                width += g.width;
                row.push(g);
            }
            lines.push((row, width));
        }

        let mut metrics = DWRITE_FONT_METRICS::default();
        unsafe {
            fonts[0].GetMetrics(&mut metrics);
        }
        let units = s.size / metrics.designUnitsPerEm as f32;
        let ascent = metrics.ascent as f32 * units;
        let descent = metrics.descent as f32 * units;
        let line_height = (ascent + descent).ceil();
        let ink_height = if s.scale == 1. {
            ascent.round() + descent.round()
        } else {
            ascent + descent
        };
        let ascent = if s.scale == 1. {
            ascent.round()
        } else {
            ascent
        };
        let mut y = ascent
            + if s.top {
                0.
            } else {
                ((s.h as f32 / s.scale).round()
                    - ink_height
                    - line_height * (lines.len() - 1) as f32)
                    * 0.5
            };
        let mut buf = SharedPixelBuffer::<Rgba8Pixel>::new(s.w as u32, s.h as u32);
        let palette = blends(s);
        let dst = buf.make_mut_bytes();
        for (row, width) in lines {
            let mut x = (available - width) * s.align as f32 * 0.5;
            for chunk in row.chunk_by(|a, b| a.family == b.family) {
                let face = &fonts[chunk[0].family];
                let mut advances = Vec::with_capacity(chunk.len());
                let mut indices = Vec::with_capacity(chunk.len());
                // Six phases per pixel preserve the fractional position of
                // each glyph independently of the label's rounded origin.
                let phase = |x: f32| ((x * s.scale + s.dx) * 6.).floor() / 6.;
                let start = phase(x);
                for g in chunk {
                    x += g.width;
                    advances.push(phase(x) - phase(x - g.width));
                    indices.push(g.index);
                }
                let mut run = DWRITE_GLYPH_RUN {
                    fontFace: ManuallyDrop::new(Some(face.clone())),
                    fontEmSize: s.size * s.scale,
                    glyphCount: indices.len() as u32,
                    glyphIndices: indices.as_ptr(),
                    glyphAdvances: advances.as_ptr(),
                    ..Default::default()
                };
                // SAFETY: advances and indices remain allocated for this synchronous
                // call. Release our one face reference on both success and failure.
                let analysis = unsafe {
                    let result = self.factory.CreateGlyphRunAnalysis(
                        &run,
                        1.,
                        None,
                        if s.scale == 1. {
                            DWRITE_RENDERING_MODE_GDI_CLASSIC
                        } else {
                            DWRITE_RENDERING_MODE_NATURAL
                        },
                        DWRITE_MEASURING_MODE_GDI_CLASSIC,
                        start,
                        (y * s.scale + s.dy).round(),
                    );
                    ManuallyDrop::drop(&mut run.fontFace);
                    result.ok()?
                };
                let kind = DWRITE_TEXTURE_CLEARTYPE_3x1;
                let mut r = unsafe { analysis.GetAlphaTextureBounds(kind).ok()? };
                r.left = r.left.max(0);
                r.top = r.top.max(0);
                r.right = r.right.min(s.w);
                r.bottom = r.bottom.min(s.h);
                if r.left >= r.right || r.top >= r.bottom {
                    continue;
                }
                let stride = (r.right - r.left) as usize * 3;
                let mut mask = vec![0; stride * (r.bottom - r.top) as usize];
                unsafe {
                    analysis.CreateAlphaTexture(kind, &r, &mut mask).ok()?;
                }
                for (line, source) in mask.chunks_exact(stride).enumerate() {
                    let offset = ((line + r.top as usize) * s.w as usize + r.left as usize) * 4;
                    for (p, c) in dst[offset..]
                        .chunks_exact_mut(4)
                        .zip(source.chunks_exact(3))
                    {
                        if c == [0, 0, 0] {
                            continue;
                        }
                        if s.paper.alpha() < 255 {
                            // Translucent surfaces need a channel-neutral alpha
                            // mask; they can move over arbitrary desktop colors.
                            let coverage =
                                (c[0] as u32 * 5 + c[1] as u32 * 6 + c[2] as u32 * 5) / 16;
                            p.copy_from_slice(&[
                                s.ink.red(),
                                s.ink.green(),
                                s.ink.blue(),
                                ((coverage * s.ink.alpha() as u32 + 127) / 255) as u8,
                            ]);
                            continue;
                        }
                        for channel in 0..3 {
                            p[channel] = palette[channel][c[channel] as usize];
                        }
                        p[3] = 255;
                    }
                }
            }
            y += line_height;
        }
        Some(Image::from_rgba8(buf))
    }
}

// Subpixel coverage is applied in the Windows text gamma space. Uncovered
// pixels stay transparent so borders and rounded corners are untouched.
fn blends(s: &TextSpec) -> [[u8; 256]; 3] {
    let ink = s.ink.to_argb_u8();
    let bg = s.paper.to_argb_u8();
    let linear = |v: u8| ((v as f64 / 255.).powf(1.2) * 65280.).round() as usize;
    std::array::from_fn(|i| {
        let fg = linear([ink.red, ink.green, ink.blue][i]);
        let base = linear([bg.red, bg.green, bg.blue][i]);
        std::array::from_fn(|a| {
            let a = (a * s.ink.alpha() as usize + 127) / 255;
            let v = (fg * a + base * (255 - a)) / 255;
            (((v >> 4) as f64 / 4080.).powf(1. / 1.2) * 255.).round() as u8
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use slint::Color;

    fn sample() -> TextSpec {
        TextSpec {
            value: "ABC 中".into(),
            w: 120,
            h: 32,
            size: 12.,
            scale: 1.25,
            ink: Color::from_rgb_u8(31, 35, 40),
            paper: Color::from_rgb_u8(255, 240, 245),
            ..Default::default()
        }
    }

    #[test]
    fn coverage_is_monotone_and_preserves_endpoints() {
        let s = sample();
        let ramps = blends(&s);
        for (i, ramp) in ramps.iter().enumerate() {
            assert_eq!(ramp[0], [255, 240, 245][i]);
            assert_eq!(ramp[255], [31, 35, 40][i]);
            assert!(ramp.windows(2).all(|w| w[0] >= w[1]));
        }
    }

    #[test]
    fn directwrite_clips_to_bounds_and_defers_complex_shaping() {
        // Windows installations without the optional CJK fonts use Slint's
        // system fallback, just as they do at runtime.
        let Some(engine) = Engine::new() else {
            return;
        };
        let mut spec = sample();
        for scale in [1., 1.25, 1.5, 2.] {
            spec.scale = scale;
            spec.dx = -0.5;
            let image = engine.render(&spec).unwrap();
            assert_eq!((image.size().width, image.size().height), (120, 32));
        }
        spec.value = "👩‍💻".into();
        assert!(engine.render(&spec).is_none());
        spec.value = "hello".into();
        spec.w = i32::MAX;
        assert!(engine.render(&spec).is_none());
    }
}
