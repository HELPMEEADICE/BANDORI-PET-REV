//! Pixel pets use the same native renderer and alpha hit testing as Live2D.
use std::path::Path;

use crate::{Live2dError, ModelInfo};
use neocari::assets::DecodedTexture;
use neocari::moc3::{Moc3DrawableMesh, Moc3DrawableVertex};
use pet_config::ModelFormat;
use pet_pixel::{Frame, Player, Wander};

/// Geometry bridge for callers of the common model API (bounds and diagnostics).
pub struct SpriteAdapter {
    info: ModelInfo,
    textures: Vec<DecodedTexture>,
    meshes: Vec<Moc3DrawableMesh>,
    pub player: Player,
    pub wander: Wander,
    atlas_size: (u32, u32),
    pub displayed: Frame,
}

impl SpriteAdapter {
    pub fn load(path: &Path) -> Result<Self, Live2dError> {
        let (player, image) = pet_pixel::load(path)
            .map_err(|e| Live2dError::Unsupported(format!("{}: {e}", path.display())))?;
        let displayed = player.frame();
        let atlas_size = image.dimensions();
        let texture = DecodedTexture::new(image.width(), image.height(), image.into_raw());
        let mut result = Self {
            info: ModelInfo {
                format: ModelFormat::Moc,
                motion_groups: player.names().map(str::to_owned).collect(),
                expression_names: Vec::new(),
                texture_count: 1,
                canvas_width: displayed.width as f32,
                canvas_height: displayed.height as f32,
            },
            textures: vec![texture],
            meshes: Vec::new(),
            player,
            wander: Wander::new(pet_util::Rng::from_entropy()),
            atlas_size,
            displayed,
        };
        result.update(0.);
        Ok(result)
    }
    pub fn info(&self) -> &ModelInfo {
        &self.info
    }
    pub fn meshes(&self) -> &[Moc3DrawableMesh] {
        &self.meshes
    }
    pub fn textures(&self) -> &[DecodedTexture] {
        &self.textures
    }
    pub fn take_textures(&mut self) -> Vec<DecodedTexture> {
        std::mem::take(&mut self.textures)
    }
    pub fn update(&mut self, dt: f32) -> bool {
        self.player.advance(dt);
        let f = self.player.frame();
        if !self.meshes.is_empty() && self.displayed == f {
            return true;
        }
        self.displayed = f;
        let (aw, ah) = (self.atlas_size.0 as f32, self.atlas_size.1 as f32);
        let (u0, v0, u1, v1) = (
            f.x as f32 / aw,
            f.y as f32 / ah,
            (f.x + f.width) as f32 / aw,
            (f.y + f.height) as f32 / ah,
        );
        let (w, h) = (self.info.canvas_width, self.info.canvas_height);
        self.meshes = vec![Moc3DrawableMesh::from_parts(
            0,
            0,
            1.0,
            0.0,
            vec![
                Moc3DrawableVertex::new([0.0, 0.0], [u0, v0]),
                Moc3DrawableVertex::new([w, 0.0], [u1, v0]),
                Moc3DrawableVertex::new([w, h], [u1, v1]),
                Moc3DrawableVertex::new([0.0, h], [u0, v1]),
            ],
            vec![0, 1, 2, 0, 2, 3],
            vec![],
        )];
        true
    }
    pub fn play_motion(&mut self, name: &str) -> bool {
        self.player.play(name)
    }
    pub fn play_expression(&mut self, _name: &str) -> bool {
        false
    }
    pub fn clear_expression(&mut self) {}
    pub fn active_expression_count(&self) -> usize {
        0
    }
    pub fn stop_motions(&mut self) {
        self.player.stop();
    }
    pub fn is_motion_finished(&self) -> bool {
        !self.player.triggered()
    }
    pub fn active_motion_group(&self) -> Option<&str> {
        Some(self.player.active())
    }
    pub fn set_drag(&mut self, _x: f32, _y: f32) {}
    pub fn set_auto_blink(&mut self, _enabled: bool) {}
    pub fn set_auto_breath(&mut self, _enabled: bool) {}
    pub fn set_mouth_open(&mut self, _value: f32) {}
    pub fn set_lip_sync(&mut self, _open: f32, _form: f32) {}
    pub fn hit_test_area(&mut self, _x: f32, _y: f32) -> Option<String> {
        None
    }
    pub fn face_height(&self) -> Option<f32> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sprite() -> SpriteAdapter {
        SpriteAdapter::load(
            &Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../pixels/arisa.webp"),
        )
        .unwrap()
    }

    #[test]
    fn unchanged_sprite_frame_keeps_geometry_and_allocations() {
        let mut sprite = sprite();
        let meshes = sprite.meshes.as_ptr();
        let vertices = sprite.meshes[0].vertices().as_ptr();
        let original = sprite.meshes.clone();
        for _ in 0..10 {
            assert!(sprite.update(1.0 / 60.0));
            assert_eq!(sprite.meshes, original);
            assert_eq!(sprite.meshes.as_ptr(), meshes);
            assert_eq!(sprite.meshes[0].vertices().as_ptr(), vertices);
        }
        assert!(sprite.update(0.25));
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.125, 0.0]);
        assert!(sprite.update(1.875));
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.0, 0.0]);
    }

    #[test]
    fn sprite_motion_changes_and_completion_update_the_displayed_row() {
        let mut sprite = sprite();
        assert!(sprite.play_motion("waving"));
        sprite.update(0.0);
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.0, 3. / 9.]);
        sprite.update(0.5);
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.125, 3. / 9.]);
        sprite.update(1.5);
        assert_eq!(sprite.active_motion_group(), Some("idle"));
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.0, 0.0]);
        sprite.update(0.25);
        sprite.stop_motions();
        sprite.update(0.0);
        assert_eq!(sprite.meshes[0].vertices()[0].uv(), [0.0, 0.0]);
        assert!(!sprite.play_motion("missing"));
    }
}
