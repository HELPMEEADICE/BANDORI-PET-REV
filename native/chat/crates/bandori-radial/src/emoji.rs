//! Slint's outline-only software text path cannot render COLR or bitmap emoji.
//! Rasterize color layers once at the destination DPR, using the platform emoji font.
use fontdb::{Database, Family, Query};
use swash::scale::{Render, ScaleContext, Source, StrikeWith};
use tiny_skia::{IntSize, Pixmap, PixmapPaint, Transform};

pub struct Emoji {
    fonts: Database,
    context: ScaleContext,
}
impl Default for Emoji {
    fn default() -> Self {
        let mut fonts = Database::new();
        #[cfg(windows)]
        if let Some(root) = std::env::var_os("WINDIR") {
            let dir = std::path::Path::new(&root).join("Fonts");
            if fonts.load_font_file(dir.join("SegoeUIEmoji.ttf")).is_err() {
                let _ = fonts.load_font_file(dir.join("seguiemj.ttf"));
            }
        }
        #[cfg(target_os = "macos")]
        let _ = fonts.load_font_file("/System/Library/Fonts/Apple Color Emoji.ttc");
        if fonts.is_empty() {
            fonts.load_system_fonts();
        }
        Self {
            fonts,
            context: ScaleContext::new(),
        }
    }
}
impl Emoji {
    pub fn draw(&mut self, p: &mut Pixmap, text: &str, em: f32, baseline: f32) -> bool {
        let mut chars = text.chars().filter(|&c| c != '\u{fe0f}');
        let Some(c) = chars.next() else { return false };
        if chars.next().is_some() {
            return false;
        }
        let family = [
            "Segoe UI Emoji",
            "Apple Color Emoji",
            "Noto Color Emoji",
            "Twemoji Mozilla",
        ]
        .map(Family::Name);
        let Some(id) = self.fonts.query(&Query {
            families: &family,
            ..Default::default()
        }) else {
            return false;
        };
        let scale = p.width() as f32 / 80.;
        self.fonts
            .with_face_data(id, |data, index| {
                let font = swash::FontRef::from_index(data, index as usize)?;
                let glyph = font.charmap().map(c);
                if glyph == 0 {
                    return None;
                }
                let advance = font
                    .glyph_metrics(&[])
                    .scale(em)
                    .advance_width(glyph)
                    .round();
                let mut scaler = self.context.builder(font).size(em * scale).build();
                let mut bitmap = Render::new(&[
                    Source::ColorOutline(0),
                    Source::ColorBitmap(StrikeWith::BestFit),
                ])
                .render(&mut scaler, glyph)?;
                let pos = bitmap.placement;
                if matches!(bitmap.source, Source::ColorBitmap(_)) {
                    for pixel in bitmap.data.as_chunks_mut::<4>().0 {
                        let a = pixel[3] as u16;
                        for c in &mut pixel[..3] {
                            *c = ((*c as u16 * a + 127) / 255) as u8;
                        }
                    }
                }
                let source =
                    Pixmap::from_vec(bitmap.data, IntSize::from_wh(pos.width, pos.height)?)?;
                p.draw_pixmap(
                    ((40. - advance / 2.).floor() * scale).round() as i32 + pos.left,
                    (baseline * scale).round() as i32 - pos.top,
                    source.as_ref(),
                    &PixmapPaint::default(),
                    Transform::identity(),
                    None,
                );
                Some(())
            })
            .flatten()
            .is_some()
    }
}
