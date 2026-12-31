//! Pixel pets. No window, GPU or Cubism dependency.
mod wander;
pub use wander::Wander;

use std::path::Path;

use serde::Deserialize;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("cannot read frames.json: {0}")]
    Read(#[from] std::io::Error),
    #[error("invalid frames.json: {0}")]
    Json(#[from] serde_json::Error),
    #[error("cannot decode pixel atlas: {0}")]
    Image(#[from] image::ImageError),
    #[error("invalid pixel atlas grid or animations")]
    Invalid,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Grid {
    total_cols: u32,
    total_rows: u32,
}

#[derive(Deserialize)]
struct Clip {
    row: u32,
    frames: u32,
    fps: Option<u32>,
    #[serde(rename = "loop")]
    looping: Option<bool>,
}

impl Clip {
    fn interval(&self) -> f64 {
        // Legacy sprite sheets use three beats per frame, rounded down to ms.
        let fps = self.fps.filter(|&f| f > 0).unwrap_or(8);
        (3000 / fps).max(1) as f64 / 1000.0
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Frame {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

impl Frame {
    /// Mirror the fragment shader's texel selection, including the foot anchor.
    pub fn texel(self, (x, y): (f32, f32), (w, h): (u32, u32), scale: f32) -> Option<(u32, u32)> {
        if !(x >= 0. && y >= 0. && x < w as f32 && y < h as f32) {
            return None;
        }
        let u = (x.floor() + 0.5) / w as f32;
        let v = 1. + ((y.floor() + 0.5) / h as f32 - 1.) / scale;
        if !(0.0..1.0).contains(&v) {
            return None;
        }
        Some((
            self.x + (u * self.width as f32) as u32,
            self.y + (v * self.height as f32) as u32,
        ))
    }
}

/// The player retains only metadata. Transfer the returned RGBA to the renderer.
pub fn load(path: &Path) -> Result<(Player, image::RgbaImage), Error> {
    let metadata = std::fs::read(path.with_file_name("frames.json"))?;
    let mut reader = image::ImageReader::open(path)?;
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(8192);
    limits.max_image_height = Some(8192);
    reader.limits(limits);
    let image = reader.decode()?.into_rgba8();
    Ok((Player::new(&metadata, image.dimensions())?, image))
}

pub struct Player {
    clips: Vec<(String, Clip)>,
    idle: usize,
    active: usize,
    elapsed: f64,
    width: u32,
    height: u32,
    triggered: bool,
}

impl Player {
    fn new(metadata: &[u8], (w, h): (u32, u32)) -> Result<Self, Error> {
        #[derive(Deserialize)]
        struct Manifest {
            #[serde(rename = "spriteSheet")]
            grid: Grid,
            animations: serde_json::Map<String, serde_json::Value>,
        }
        let doc: Manifest = serde_json::from_slice(metadata)?;
        let Grid {
            total_cols: cols,
            total_rows: rows,
        } = doc.grid;
        // The bundled sheets have stale frameWidth/frameHeight hints.
        if cols == 0 || rows == 0 || w < cols || h < rows || w % cols != 0 || h % rows != 0 {
            return Err(Error::Invalid);
        }
        let mut clips = Vec::new();
        for (name, value) in doc.animations {
            let clip: Clip = serde_json::from_value(value)?;
            if name.is_empty() || clip.row >= rows || !(1..=cols).contains(&clip.frames) {
                return Err(Error::Invalid);
            }
            clips.push((name, clip));
        }
        if clips.is_empty() {
            return Err(Error::Invalid);
        }
        let idle = clips
            .iter()
            .position(|(name, _)| name == "idle")
            .unwrap_or(0);
        Ok(Self {
            clips,
            idle,
            active: idle,
            elapsed: 0.,
            width: w / cols,
            height: h / rows,
            triggered: false,
        })
    }

    pub fn names(&self) -> impl Iterator<Item = &str> {
        self.clips.iter().map(|(name, _)| name.as_str())
    }

    pub fn active(&self) -> &str {
        &self.clips[self.active].0
    }

    pub fn frame(&self) -> Frame {
        let clip = &self.clips[self.active].1;
        let col = (self.elapsed / clip.interval()) as u32;
        Frame {
            x: col.min(clip.frames - 1) * self.width,
            y: clip.row * self.height,
            width: self.width,
            height: self.height,
        }
    }

    pub fn advance(&mut self, dt: f32) {
        if !dt.is_finite() || dt <= 0. {
            return;
        }
        let clip = &self.clips[self.active].1;
        self.elapsed += f64::from(dt);
        let duration = clip.frames as f64 * clip.interval();
        if self.elapsed >= duration {
            if self.triggered || clip.looping == Some(false) {
                self.stop();
            } else {
                self.elapsed %= duration;
            }
        }
    }

    pub fn stop(&mut self) {
        self.active = self.idle;
        self.elapsed = 0.;
        self.triggered = false;
    }

    pub fn triggered(&self) -> bool {
        self.triggered
    }

    /// Explicit actions get one uninterrupted cycle, even for a looping row.
    pub fn play(&mut self, name: &str) -> bool {
        let Some(index) = self.clips.iter().position(|(n, _)| n == name) else {
            return false;
        };
        self.active = index;
        self.elapsed = 0.;
        self.triggered = index != self.idle;
        true
    }

    pub fn ambient(&mut self, name: &str) {
        if self.triggered {
            return;
        }
        let index = self
            .clips
            .iter()
            .position(|(n, _)| n == name)
            .unwrap_or(self.idle);
        if self.active != index {
            self.active = index;
            self.elapsed = 0.;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const DATA: &[u8] = include_bytes!("../../../../../pixels/frames.json");

    #[test]
    fn bundled_sheets_use_real_dimensions_and_three_beats() {
        for name in ["arisa", "rana"] {
            let path = Path::new(env!("CARGO_MANIFEST_DIR"))
                .join(format!("../../../../pixels/{name}.webp"));
            let (mut player, image) = load(&path).unwrap();
            assert_eq!(image.dimensions(), (1536, 1872));
            assert_eq!(
                player.frame(),
                Frame {
                    x: 0,
                    y: 0,
                    width: 192,
                    height: 208
                }
            );
            player.advance(0.375);
            assert_eq!(player.frame().x, 192);
            player.advance(1.875);
            assert_eq!(player.frame().x, 0);
            assert!(player.play("waving"));
            player.ambient("waiting");
            player.advance(1.5);
            assert_eq!(player.frame().x, 576);
            assert_eq!(player.frame().y, 624);
            player.advance(0.5);
            assert_eq!(player.active(), "idle");
            assert!(!player.play("missing"));
        }
    }

    #[test]
    fn invalid_grid_and_out_of_bounds_rows_are_rejected() {
        assert!(Player::new(DATA, (123, 456)).is_err());
        for (key, value) in [("row", 9), ("frames", 0), ("frames", 9)] {
            let mut doc: serde_json::Value = serde_json::from_slice(DATA).unwrap();
            doc["animations"]["idle"][key] = value.into();
            assert!(Player::new(&serde_json::to_vec(&doc).unwrap(), (80, 90)).is_err());
        }
        for doc in ["{}", "[]", "null", "false"] {
            assert!(Player::new(doc.as_bytes(), (80, 90)).is_err());
        }
    }

    #[test]
    fn scaled_hit_stays_on_the_displayed_row() {
        let f = Frame {
            x: 10,
            y: 20,
            width: 10,
            height: 10,
        };
        assert_eq!(f.texel((0., 0.), (20, 20), 0.8), None);
        assert_eq!(f.texel((19., 19.), (20, 20), 0.8), Some((19, 29)));
        assert_eq!(f.texel((20., 19.), (20, 20), 1.), None);
    }
}
