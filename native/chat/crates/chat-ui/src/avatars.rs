//! Discover and crop portraits for chat, group avatars and the compact window.
use image::{imageops, ImageReader, Limits, RgbaImage};
use pet_assets::{ArchiveCache, ArchiveRevision};
use serde_json::Value;
use slint::{Image, SharedPixelBuffer};
use std::cell::RefCell;
use std::collections::VecDeque;
use std::io::Cursor;
use std::path::{Path, PathBuf};

const EXTENSIONS: [&str; 3] = ["png", "jpg", "webp"];

// Stable profile keys from bandori_models/collections_data.py. Some model
// names (e.g. Maya and Rui) are also names in the regular collection.
fn pack(id: &str) -> (&str, &str) {
    let stem = match id {
        "rs_101" => "karen",
        "rs_102" => "hikari",
        "rs_103" => "mahiru",
        "rs_104" => "claudine",
        "rs_105" => "maya",
        "rs_106" => "junna",
        "rs_107" => "nana",
        "rs_108" => "futaba",
        "rs_109" => "kaoruko",
        "rs_201" => "tamao",
        "rs_202" => "ichie",
        "rs_203" => "fumi",
        "rs_204" => "rui",
        "rs_205" => "yuyuko",
        "rs_301" => "aruru",
        "rs_302" => "misora",
        "rs_303" => "lalafin",
        "rs_304" => "tsukasa",
        "rs_305" => "shizuha",
        "rs_401" => "akira",
        "rs_402" => "michiru",
        "rs_403" => "meifan",
        "rs_404" => "shiori",
        "rs_405" => "yachiyo",
        "rs_406" => "stella",
        "rs_407" => "shiro",
        "rs_408" => "ryoko",
        "rs_409" => "minku",
        "rs_410" => "kuina",
        "rs_501" => "koharu",
        "rs_502" => "suzu",
        "rs_503" => "hisame",
        _ => return ("models", id),
    };
    ("revue_starlight_models", stem)
}

fn crop_bounds(image: &RgbaImage, head: bool) -> (u32, u32, u32) {
    let (w, h) = image.dimensions();
    let square = w.min(h);
    if !head {
        return ((w - square) / 2, (h - square) / 2, square);
    }
    // Sample opaque pixels, allowing a one-sample border around the body.
    let step = (square / 180).max(1);
    let (mut left, mut top, mut right, mut bottom) = (w, h, 0, 0);
    for y in (0..h).step_by(step as usize) {
        for x in (0..w).step_by(step as usize) {
            if image.get_pixel(x, y)[3] > 12 {
                left = left.min(x.saturating_sub(step));
                top = top.min(y.saturating_sub(step));
                right = right.max((x + step + 1).min(w));
                bottom = bottom.max((y + step + 1).min(h));
            }
        }
    }
    if right == 0 {
        (left, top, right, bottom) = (0, 0, w, h);
    }
    let width = f64::from(right - left);
    let height = f64::from(bottom - top);
    let (mut sum, mut count) = (0_u64, 0_u64);
    for y in (top..top + (height * 0.42) as u32).step_by(step as usize) {
        for x in (left..right).step_by(step as usize) {
            if image.get_pixel(x, y)[3] > 12 {
                sum += u64::from((x - left) / step);
                count += 1;
            }
        }
    }
    let center_x = f64::from(left)
        + if count == 0 {
            width / 2.
        } else {
            sum as f64 / count as f64 * f64::from(step)
        };
    let center_y = f64::from(top) + height * 0.23;
    let side = ((height * 0.30)
        .max(width.min(height) * 0.45)
        .min(height * 0.38) as u32)
        .clamp(1, square);
    let origin = |center: f64| (center - f64::from(side) / 2.).round_ties_even() as u32;
    (
        origin(center_x).min(w - side),
        origin(center_y).min(h - side),
        side,
    )
}

fn thumbnail(image: &RgbaImage, head: bool, size: u32) -> RgbaImage {
    let (left, top, side) = crop_bounds(image, head);
    let mut crop = imageops::crop_imm(image, left, top, side, side).to_image();
    // Filter premultiplied colors so transparent texels cannot tint the edges.
    for p in crop.pixels_mut() {
        let a = u16::from(p[3]);
        for c in &mut p.0[..3] {
            *c = ((u16::from(*c) * a + 127) / 255) as u8;
        }
    }
    let mut out = imageops::resize(&crop, size, size, imageops::FilterType::Triangle);
    let radius = size as f32 * 0.5;
    for (x, y, p) in out.enumerate_pixels_mut() {
        let d = (x as f32 + 0.5 - radius).hypot(y as f32 + 0.5 - radius);
        let coverage = (radius + 0.5 - d).clamp(0., 1.);
        for c in &mut p.0 {
            *c = (f32::from(*c) * coverage).round() as u8;
        }
    }
    out
}

fn decode(bytes: &[u8]) -> Option<RgbaImage> {
    let mut reader = ImageReader::new(Cursor::new(bytes))
        .with_guessed_format()
        .ok()?;
    let mut limits = Limits::default();
    limits.max_image_width = Some(16384);
    limits.max_image_height = Some(16384);
    limits.max_alloc = Some(256 << 20);
    reader.limits(limits);
    reader.decode().ok().map(|img| img.into_rgba8())
}

#[derive(PartialEq)]
struct Key {
    path: PathBuf,
    revision: ArchiveRevision,
    head: bool,
    size: u32,
}

#[derive(Default)]
struct Cache {
    archives: ArchiveCache,
    thumbnails: VecDeque<(Key, Image)>,
}

thread_local! {
    static CACHE: RefCell<Cache> = RefCell::new(Cache::default());
}

impl Cache {
    fn archived(&mut self, path: &Path, stem: &str) -> Option<RgbaImage> {
        let files = self.archives.list_files(path).ok()?;
        let member = EXTENSIONS
            .iter()
            .flat_map(|ext| {
                [
                    format!("character.{ext}"),
                    format!("{stem}/character.{ext}"),
                ]
            })
            .find(|name| files.binary_search(name).is_ok())?;
        let batch = self
            .archives
            .read_batch(path, std::slice::from_ref(&member), true)
            .ok()?;
        decode(batch.get(&member)?)
    }

    fn load(
        &mut self,
        path: PathBuf,
        archive: Option<&str>,
        head: bool,
        size: u32,
    ) -> Option<Image> {
        let revision = ArchiveRevision::read(&path).ok()?;
        let key = Key {
            path,
            revision,
            head,
            size,
        };
        if let Some((_, image)) = self.thumbnails.iter().find(|(entry, _)| entry == &key) {
            return Some(image.clone());
        }
        let source = match archive {
            Some(stem) => self.archived(&key.path, stem)?,
            None if revision.size <= pet_assets::MAX_MEMBER_BYTES as u64 => {
                decode(&std::fs::read(&key.path).ok()?)?
            }
            None => return None,
        };
        let thumb = thumbnail(&source, head, size);
        let result = Image::from_rgba8_premultiplied(SharedPixelBuffer::clone_from_slice(
            thumb.as_raw(),
            size,
            size,
        ));
        if self.thumbnails.len() == 96 {
            self.thumbnails.pop_front();
        }
        self.thumbnails.push_back((key, result.clone()));
        Some(result)
    }
}

/// A missing image lets the Slint component render the name's first character.
pub fn avatar(
    base: &Path,
    data: &Path,
    config: &Value,
    character: &str,
    user: bool,
    size: u32,
) -> Image {
    if !(1..=512).contains(&size) {
        return Image::default();
    }
    let custom = if user {
        &config["user_avatar_path"]
    } else {
        &config["chat_avatar_paths"][character]
    };
    CACHE.with_borrow_mut(|cache| {
        let roots = std::iter::once(data).chain((base != data).then_some(base));
        if let Some(path) = custom.as_str().map(str::trim).filter(|s| !s.is_empty()) {
            for root in roots.clone() {
                if let Some(img) = cache.load(root.join(path), None, false, size) {
                    return img;
                }
            }
        }
        if user || matches!(character, "" | "." | "..") || character.contains(['/', '\\', ':']) {
            return Image::default();
        }
        let (folder, stem) = pack(character);
        for root in roots {
            let models = root.join(folder);
            let archive = models.join(format!("{stem}.zst"));
            if let Some(img) = cache.load(archive, Some(stem), true, size) {
                return img;
            }
            for ext in EXTENSIONS {
                let path = models.join(stem).join(format!("character.{ext}"));
                if let Some(img) = cache.load(path, None, true, size) {
                    return img;
                }
            }
        }
        Image::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::Rgba;

    #[test]
    fn crops_match_center_and_off_center_portrait() {
        let image = RgbaImage::from_fn(100, 200, |x, y| {
            let body = (30..90).contains(&x) && (10..190).contains(&y);
            Rgba([255, 0, 0, if body { 255 } else { 12 }])
        });
        assert_eq!(crop_bounds(&image, false), (0, 50, 100));
        assert_eq!(crop_bounds(&image, true), (32, 24, 54));
    }

    #[test]
    fn scales_alpha_and_clips_corners() {
        let image = RgbaImage::from_pixel(60, 60, Rgba([255, 128, 0, 128]));
        let result = thumbnail(&image, false, 34);
        assert_eq!(result.get_pixel(0, 0).0, [0; 4]);
        assert_eq!(result.get_pixel(17, 17).0, [128, 64, 0, 128]);
    }

    #[test]
    fn collections_with_the_same_stem_stay_separate() {
        assert_eq!(pack("rs_204"), ("revue_starlight_models", "rui"));
        assert_eq!(pack("rui"), ("models", "rui"));
    }

    #[test]
    fn load_profile_paths_and_fallback_models() {
        let root = std::env::temp_dir().join(format!(
            "chat-avatar-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir(&root).unwrap();
        let data = root.join("data");
        let model = root.join("revue_starlight_models/rui/character.png");
        std::fs::create_dir_all(model.parent().unwrap()).unwrap();
        std::fs::create_dir(&data).unwrap();
        let source = RgbaImage::from_pixel(12, 24, Rgba([255, 127, 63, 255]));
        source.save(&model).unwrap();
        source.save(data.join("头像.png")).unwrap();
        let config = serde_json::json!({
            "chat_avatar_paths": {"kasumi": "头像.png"},
            "user_avatar_path": data.join("头像.png"),
        });
        let width = |who, user| avatar(&root, &data, &config, who, user, 34).size().width;
        assert_eq!(width("", true), 34);
        assert_eq!(width("kasumi", false), 34);
        assert_eq!(width("rs_204", false), 34);
        assert_eq!(width("rui", false), 0);
        std::fs::write(data.join("头像.png"), b"invalid").unwrap();
        assert_eq!(width("", true), 0);
        std::fs::remove_dir_all(&root).unwrap();
    }
}
