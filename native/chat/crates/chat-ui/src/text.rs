//! DirectWrite text for the Win32 host. Slint still owns layout, accessibility,
//! input, and shaping for strings outside the simple Latin/Han run model.
use crate::{TextPaint, TextSpec};
use slint::{Color, Image, Rgba8Pixel, SharedPixelBuffer};
use std::{cell::RefCell, collections::HashMap, mem::ManuallyDrop, rc::Rc};
use windows::core::PCWSTR;
use windows::{
    core::{w, BOOL},
    Win32::Graphics::DirectWrite::*,
};

pub fn install(paint: TextPaint<'_>) {
    let engine = Engine::new().map(Rc::new);
    let labels = engine.clone();
    paint.on_raster(move |spec| {
        labels
            .as_ref()
            .and_then(|e| e.render(&spec))
            .unwrap_or_default()
    });
    paint.on_selection(move |spec, paper| {
        engine
            .as_ref()
            .and_then(|e| e.draw(&spec, Some(paper)))
            .unwrap_or_default()
    });
}

struct Engine {
    factory: IDWriteFactory,
    analyzer: IDWriteTextAnalyzer,
    families: [IDWriteFontFamily; 2],
    masks: RefCell<MaskCache>,
}

#[derive(Default)]
struct MaskCache {
    bytes: usize,
    entries: HashMap<MaskKey, Mask>,
}

#[derive(Clone, Copy, Hash, PartialEq, Eq)]
struct MaskKey {
    em: u32,
    family: usize,
    weight: i32,
    index: u16,
    phase: u8,
    classic: bool,
}

struct Mask {
    left: i32,
    top: i32,
    width: usize,
    coverage: Vec<u8>,
}

#[derive(Clone, Copy)]
struct Glyph {
    code: u16,
    break_after: bool,
    index: u16,
    family: usize,
    width: f32,
}

// GetKerningPairAdjustments only reads legacy pair data. The same Segoe UI
// face can have different GPOS adjustments, so use the OpenType analyzer.
// Retain integer hinting at 96 DPI and 26.6 fixed point at other scales.
fn kern(
    analyzer: &IDWriteTextAnalyzer,
    face: &IDWriteFontFace,
    run: &mut [Glyph],
    size: f32,
    classic: bool,
) -> Option<()> {
    let n = run.len();
    let length = n as u32;
    let text = run.iter().map(|g| g.code).collect::<Vec<_>>();
    let mut clusters = vec![0u16; n];
    let mut properties = vec![DWRITE_SHAPING_TEXT_PROPERTIES::default(); n];
    let mut indices = vec![0u16; n];
    let mut glyphs = vec![DWRITE_SHAPING_GLYPH_PROPERTIES::default(); n];
    let mut count = 0;
    let mut widths = vec![0f32; n];
    let mut offsets = vec![DWRITE_GLYPH_OFFSET::default(); n];
    let mut design = vec![DWRITE_GLYPH_METRICS::default(); n];
    let mut metrics = DWRITE_FONT_METRICS::default();
    let script = DWRITE_SCRIPT_ANALYSIS::default();
    let locale = w!("en-US");
    let mut feature = DWRITE_FONT_FEATURE {
        nameTag: DWRITE_FONT_FEATURE_TAG_KERNING,
        parameter: 1,
    };
    let features = DWRITE_TYPOGRAPHIC_FEATURES {
        features: &mut feature,
        featureCount: 1,
    };
    let ptr = std::ptr::from_ref(&features);
    // SAFETY: the Latin subset uses one UTF-16 unit per character. The
    // reported capacity of each output buffer is n. All buffers, the
    // feature array and the COM objects live until both calls return.
    unsafe {
        face.GetMetrics(&mut metrics);
        analyzer
            .GetGlyphs(
                PCWSTR(text.as_ptr()),
                length,
                face,
                false,
                false,
                &script,
                locale,
                None,
                Some(&ptr),
                Some(&length),
                1,
                length,
                clusters.as_mut_ptr(),
                properties.as_mut_ptr(),
                indices.as_mut_ptr(),
                glyphs.as_mut_ptr(),
                &mut count,
            )
            .ok()?;
        if count != length || indices.iter().zip(run.iter()).any(|(&id, g)| id != g.index) {
            // Defer ligatures and nontrivial clusters to Slint's shaping engine.
            return None;
        }
        analyzer
            .GetGlyphPlacements(
                PCWSTR(text.as_ptr()),
                clusters.as_ptr(),
                properties.as_mut_ptr(),
                length,
                indices.as_ptr(),
                glyphs.as_ptr(),
                length,
                face,
                size,
                false,
                false,
                &script,
                locale,
                Some(&ptr),
                Some(&length),
                1,
                widths.as_mut_ptr(),
                offsets.as_mut_ptr(),
            )
            .ok()?;
        face.GetDesignGlyphMetrics(indices.as_ptr(), length, design.as_mut_ptr(), false)
            .ok()?;
    }
    let unit = size / metrics.designUnitsPerEm as f32;
    let precision = if classic { 1. } else { 64. };
    for ((g, width), data) in run.iter_mut().zip(widths).zip(design) {
        let shift = width - unit * data.advanceWidth as f32;
        g.width += (shift * precision).round() / precision;
    }
    Some(())
}

// Carry into the next pixel at the last 26.6 position. Quantize the
// origin before reducing to six horizontal coverage phases, including
// negative offsets for a label that starts between two device pixels.
fn glyph_origin(x: f32, classic: bool) -> (i32, u8) {
    if classic {
        return (x.round() as i32, 0);
    }
    let fixed = (x * 64.).floor() as i32 + 1;
    (fixed.div_euclid(64), (fixed.rem_euclid(64) * 6 / 64) as u8)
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
                analyzer: factory.CreateTextAnalyzer().ok()?,
                factory,
                masks: RefCell::default(),
                families: [family(w!("Segoe UI"))?, family(w!("Microsoft YaHei UI"))?],
            })
        }
    }

    fn mask(&self, face: &IDWriteFontFace, key: MaskKey) -> Option<Mask> {
        let mut run = DWRITE_GLYPH_RUN {
            fontFace: ManuallyDrop::new(Some(face.clone())),
            fontEmSize: f32::from_bits(key.em),
            glyphCount: 1,
            glyphIndices: &key.index,
            ..Default::default()
        };
        let mode = if key.classic {
            DWRITE_RENDERING_MODE_GDI_CLASSIC
        } else {
            DWRITE_RENDERING_MODE_NATURAL
        };
        // SAFETY: key.index is valid throughout the call. DirectWrite retains
        // its own face reference, so release ours even if analysis fails.
        let analysis = unsafe {
            let result = self.factory.CreateGlyphRunAnalysis(
                &run,
                1.,
                None,
                mode,
                DWRITE_MEASURING_MODE_GDI_CLASSIC,
                key.phase as f32 / 6.,
                0.,
            );
            ManuallyDrop::drop(&mut run.fontFace);
            result.ok()?
        };
        let kind = DWRITE_TEXTURE_CLEARTYPE_3x1;
        let rect = unsafe { analysis.GetAlphaTextureBounds(kind).ok()? };
        let width = usize::try_from(rect.right.checked_sub(rect.left)?).ok()?;
        let height = usize::try_from(rect.bottom.checked_sub(rect.top)?).ok()?;
        let len = width.checked_mul(height)?.checked_mul(3)?;
        if len > 2_000_000 {
            return None;
        }
        let mut coverage = vec![0; len];
        if len != 0 {
            // SAFETY: the slice covers all three channels in the requested bounds.
            unsafe {
                analysis
                    .CreateAlphaTexture(kind, &rect, &mut coverage)
                    .ok()?;
            }
        }
        Some(Mask {
            left: rect.left,
            top: rect.top,
            width,
            coverage,
        })
    }

    fn render(&self, s: &TextSpec) -> Option<Image> {
        self.draw(s, None)
    }

    fn draw(&self, s: &TextSpec, selection: Option<Color>) -> Option<Image> {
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
                code: ch as u16,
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
            let mut glyphs = line.chars().map(glyph).collect::<Option<Vec<_>>>()?;
            for run in glyphs.chunk_by_mut(|a, b| a.family == b.family) {
                if run[0].family == 0 && run.len() > 1 {
                    kern(&self.analyzer, &fonts[0], run, s.size, s.scale == 1.)?;
                }
            }
            for (ch, g) in line.chars().zip(glyphs) {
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
                        let limit = if "，。、！？：；）】》”".contains(ch) && row.len() > 1
                        {
                            row.len() - 1
                        } else if g.family == 1 {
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
        if let Some(highlight) = selection {
            // A newly opened line edit selects its entire value. Use the
            // advances after shaping, including spaces and pair adjustments.
            // Defer scrolling, partial selections and composition to Slint.
            if lines.len() != 1 || s.elide || s.multiline || highlight.alpha() != 255 {
                return None;
            }
            let width = lines[0].1;
            let logical_height = (s.h as f32 / s.scale).round();
            let leading = ((logical_height - line_height) * 0.5).floor();
            let right = width * s.scale + s.dx;
            if leading < 0. || width <= 0. || right > s.w as f32 - 1. {
                return None;
            }
            y = leading + ascent;
            // Round endpoints, not the extent: half a physical pixel at
            // either edge can change the rounded width or height by one.
            let bound = |v: f32, limit: i32| v.round().clamp(0., limit as f32) as usize;
            let x0 = bound(s.dx, s.w);
            let x1 = bound(right, s.w);
            let y0 = bound(leading * s.scale + s.dy, s.h);
            let y1 = bound((leading + line_height) * s.scale + s.dy, s.h);
            if x1 <= x0 || y1 <= y0 {
                return None;
            }
            let pixel = Rgba8Pixel {
                r: highlight.red(),
                g: highlight.green(),
                b: highlight.blue(),
                a: 255,
            };
            for row in buf
                .make_mut_slice()
                .chunks_exact_mut(s.w as usize)
                .take(y1)
                .skip(y0)
            {
                row[x0..x1].fill(pixel);
            }
        }
        let palette = blends(s);
        let dst = buf.make_mut_bytes();
        for (row, width) in lines {
            let mut x = (available - width) * s.align as f32 * 0.5;
            let mut cache = self.masks.borrow_mut();
            for g in row {
                // Six phases per pixel. Composite neighbouring glyphs separately:
                // at a shared edge the next stroke covers the previous one.
                let origin = x * s.scale + s.dx;
                let (left, phase) = glyph_origin(origin, s.scale == 1.);
                x += g.width;
                let key = MaskKey {
                    family: g.family,
                    index: g.index,
                    em: (s.size * s.scale).to_bits(),
                    weight: weight.0,
                    phase,
                    classic: s.scale == 1.,
                };
                if !cache.entries.contains_key(&key) {
                    let mask = self.mask(&fonts[g.family], key)?;
                    if cache.bytes + mask.coverage.len() > 4_000_000 || cache.entries.len() >= 2048
                    {
                        cache.entries.clear();
                        cache.bytes = 0;
                    }
                    cache.bytes += mask.coverage.len();
                    cache.entries.insert(key, mask);
                }
                let mask = cache.entries.get(&key)?;
                if mask.coverage.is_empty() {
                    continue;
                }
                let x0 = left + mask.left;
                let y0 = (y * s.scale + s.dy).round() as i32 + mask.top;
                let ink = [s.ink.red(), s.ink.green(), s.ink.blue()];
                for (line, source) in mask.coverage.chunks_exact(mask.width * 3).enumerate() {
                    let py = y0 + line as i32;
                    if !(0..s.h).contains(&py) {
                        continue;
                    }
                    for (col, c) in source.as_chunks::<3>().0.iter().enumerate() {
                        let px = x0 + col as i32;
                        if !(0..s.w).contains(&px) || *c == [0, 0, 0] {
                            continue;
                        }
                        let offset = ((py * s.w + px) * 4) as usize;
                        let p = &mut dst[offset..offset + 4];
                        if s.paper.alpha() < 255 {
                            let coverage =
                                (c[0] as u32 * 5 + c[1] as u32 * 6 + c[2] as u32 * 5) / 16;
                            let a = (coverage * s.ink.alpha() as u32 + 127) / 255;
                            let alpha = a + (p[3] as u32 * (255 - a) + 127) / 255;
                            p[..3].copy_from_slice(&ink);
                            p[3] = alpha as u8;
                        } else {
                            for channel in 0..3 {
                                p[channel] = if p[3] == 0 {
                                    palette[channel][c[channel] as usize]
                                } else {
                                    blend(
                                        ink[channel],
                                        p[channel],
                                        c[channel] as usize,
                                        s.ink.alpha(),
                                    )
                                };
                            }
                            p[3] = 255;
                        }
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
fn blend(ink: u8, paper: u8, coverage: usize, alpha: u8) -> u8 {
    use std::sync::LazyLock;
    static LINEAR: LazyLock<[usize; 256]> = LazyLock::new(|| {
        std::array::from_fn(|i| ((i as f64 / 255.).powf(1.2) * 65280.).round() as usize)
    });
    static ENCODE: LazyLock<[u8; 4081]> = LazyLock::new(|| {
        std::array::from_fn(|i| ((i as f64 / 4080.).powf(1. / 1.2) * 255.).round() as u8)
    });
    let a = (coverage * alpha as usize + 127) / 255;
    let v = (LINEAR[ink as usize] * a + LINEAR[paper as usize] * (255 - a)) / 255;
    ENCODE[v >> 4]
}

fn blends(s: &TextSpec) -> [[u8; 256]; 3] {
    let ink = [s.ink.red(), s.ink.green(), s.ink.blue()];
    let bg = [s.paper.red(), s.paper.green(), s.paper.blue()];
    std::array::from_fn(|i| std::array::from_fn(|a| blend(ink[i], bg[i], a, s.ink.alpha())))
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
    fn subpixel_coverage_transitions_include_the_next_origin() {
        let mut previous = (-1, 0);
        let steps = (0..64)
            .filter(|n| {
                let phase = glyph_origin(*n as f32 / 64., false);
                let changed = previous != phase;
                previous = phase;
                changed
            })
            .collect::<Vec<_>>();
        assert_eq!(steps, [0, 10, 21, 31, 42, 53, 63]);
        assert_eq!(glyph_origin(-0.25, false), (-1, 4));
        assert_eq!(glyph_origin(-1. / 64., false), (0, 0));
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
    fn initial_selection_includes_spaces_but_defers_scrolling_and_complex_text() {
        let Some(engine) = Engine::new() else {
            return;
        };
        let mut spec = sample();
        spec.value = "    ".into();
        spec.dx = 1.5;
        spec.dy = 0.5;
        let highlight = Color::from_rgb_u8(92, 27, 177);
        let selected = engine.draw(&spec, Some(highlight)).unwrap();
        let pixels = selected.to_rgba8().unwrap();
        let row = &pixels.as_slice()[16 * 120..17 * 120];
        assert_eq!(row[1].a, 0);
        assert_eq!(row[2].r, highlight.red());
        assert_eq!(row[2].a, 255);
        assert_eq!(row[119].a, 0);
        spec.value = "An input that must scroll horizontally".into();
        assert!(engine.draw(&spec, Some(highlight)).is_none());
        spec.value = "👩‍💻".into();
        assert!(engine.draw(&spec, Some(highlight)).is_none());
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
