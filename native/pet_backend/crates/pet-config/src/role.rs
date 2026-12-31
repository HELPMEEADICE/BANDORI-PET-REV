//! Project a role from the shared application settings document.

use std::path::Path;

use serde::Deserialize;
use serde_json::{json, Map, Value};

use crate::{Config, ModelEntry, ModelFormat};

// Each JSON value is deserialized against its own destination field. Missing or
// malformed legacy settings leave that field's native default in place.
macro_rules! read_fields {
    ($source:ident.$lookup:ident, $target:expr; $($field:ident),+ $(,)?) => {
        $(
            if let Some(parsed) = $source.$lookup(stringify!($field))
                .and_then(|value| Deserialize::deserialize(value).ok())
            {
                $target.$field = parsed;
            }
        )+
    };
}

/// Projects display, behavior and costume-specific settings without modifying the
/// source. Startup and live settings updates use the same precedence and defaults.
pub fn project_role(
    raw: &Map<String, Value>,
    character: &str,
    costume: &str,
    path: &str,
    assets_root: &Path,
) -> (Config, ModelEntry) {
    let mut config = Config {
        character: character.into(),
        costume: costume.into(),
        ..Config::default()
    };
    read_fields!(raw.get, config;
        fps, show_fps, vsync, gpu_acceleration, opacity, live2d_quality, live2d_scale,
        moc_legacy_framing_enabled, live2d_hit_alpha_threshold, game_topmost,
        obs_window_capture_compatible, hide_live2d_model, drag_locked, move_all_roles_together,
        wayland_hyprland_global_pointer_allowed,
        live2d_head_tracking_enabled, live2d_mutual_gaze_enabled, live2d_idle_actions_enabled,
        live2d_random_actions_enabled, emotion_behavior_enabled, music_bounce_enabled,
        click_motion_actions,
    );
    config.fps = config.fps.clamp(15, 240);
    config.opacity = config.opacity.clamp(0.05, 1.0);
    for key in ["moc3_leg_crop_enabled", "moc3_visible_height"] {
        if let Some(value) = raw.get(key) {
            config.extras.insert(key.into(), value.clone());
        }
    }

    let mut entry_map = raw
        .get("models")
        .and_then(Value::as_array)
        .and_then(|models| {
            models
                .iter()
                .find(|e| e["character"] == character && e["costume"] == costume)
        })
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    // Legacy single-role configs stored the mode and coordinates at the root.
    if raw.get("character").and_then(Value::as_str) == Some(character)
        && raw.get("costume").and_then(Value::as_str) == Some(costume)
    {
        for key in [
            "pet_mode",
            "pixel_window_x",
            "pixel_window_y",
            "pixel_window_placement",
        ] {
            if let Some(value) = raw.get(key) {
                entry_map.entry(key).or_insert_with(|| value.clone());
            }
        }
    }
    let key = format!("{character}\t{costume}");
    if let Some(profile) = raw
        .get("model_action_settings")
        .and_then(|v| v.get(&key))
        .and_then(Value::as_object)
    {
        entry_map.extend(profile.clone());
    }
    entry_map.insert(
        "pixel_path".into(),
        json!(assets_root.join("pixels").join(format!("{character}.webp"))),
    );
    let mut entry = ModelEntry::new(character, costume, path, ModelFormat::from_path(path));
    for key in ["character", "costume", "path", "format"] {
        entry_map.remove(key);
    }
    read_fields!(entry_map.remove, entry;
        pet_mode, window_x, window_y, window_width, window_height, pixel_window_x, pixel_window_y,
        default_motion, default_expression,
    );
    for (key, target, x, y) in [
        (
            "window_placement",
            &mut entry.window_placement,
            entry.window_x,
            entry.window_y,
        ),
        (
            "pixel_window_placement",
            &mut entry.pixel_window_placement,
            entry.pixel_window_x,
            entry.pixel_window_y,
        ),
    ] {
        let placement = entry_map.remove(key);
        if let Some(record) = placement
            .as_ref()
            .and_then(Value::as_object)
            .filter(|record| !record.is_empty())
        {
            read_fields!(record.get, target;
                x, y, width, height, screen_name, screen_serial, screen_manufacturer, screen_model,
                screen_geometry, screen_available_geometry, relative_x, relative_y, right_offset,
                bottom_offset, device_pixel_ratio,
            );
        } else if x != -1 || y != -1 {
            target.x = x;
            target.y = y;
            target.width = 400;
            target.height = 500;
        }
    }
    entry.extras = entry_map;
    let extras = &entry.extras;
    read_fields!(extras.get, config; click_motion_actions);
    config.models = vec![entry.clone()];
    (config, entry)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn translate(raw: &Value, character: &str, costume: &str, path: &str) -> (Config, ModelEntry) {
        project_role(
            raw.as_object().unwrap(),
            character,
            costume,
            path,
            Path::new("assets"),
        )
    }

    #[test]
    fn moc_framing_migrates_old_configs_and_remains_independent_of_zoom() {
        for (raw, expected, zoom) in [
            (json!({}), false, 100),
            (json!({"live2d_scale": 108}), false, 108),
            (
                json!({"moc_legacy_framing_enabled": true, "live2d_scale": 108}),
                true,
                108,
            ),
            (
                json!({"moc_legacy_framing_enabled": false, "live2d_scale": 150}),
                false,
                150,
            ),
            (
                json!({"moc_legacy_framing_enabled": "bad", "live2d_scale": 108}),
                false,
                108,
            ),
        ] {
            let (config, _) = translate(&raw, "taki", "casual", "model.json");
            assert_eq!(config.moc_legacy_framing_enabled, expected);
            assert_eq!(config.effective_scale_percent(), zoom as f32);
        }
    }

    #[test]
    fn show_fps_config_is_loaded_and_updated_independently() {
        let (default, _) = translate(&json!({}), "test", "default", "test.moc3");
        assert!(!default.show_fps);
        let (enabled, _) = translate(&json!({"show_fps": true}), "test", "default", "test.moc3");
        assert!(enabled.show_fps);
        let (disabled, _) = translate(&json!({"show_fps": false}), "test", "default", "test.moc3");
        assert!(!disabled.show_fps);
    }

    #[test]
    fn projects_the_selected_costume_and_keeps_unrelated_settings_out_of_the_role() {
        let raw = json!({
            "models": [
                {"character": "愛音", "costume": "別衣装", "default_expression": "wrong"},
                {"character": "愛音", "costume": "制服", "default_motion": "idle",
                 "default_expression": "smile", "pet_mode": "pixel", "window_y": -36}
            ],
            "model_action_settings": {
                "愛音\t制服": {"default_motion": "wave", "click_motion_actions": {"head": {"motion": "tap"}}}
            },
            "click_motion_actions": {"head": {"motion": "global"}},
            "dark_theme": true,
            "moc3_leg_crop_enabled": true,
            "moc3_visible_height": 550,
            "llm_api_profiles": [{"name": "unrelated"}]
        });
        let (config, entry) = translate(&raw, "愛音", "制服", "model.vrm");
        assert_eq!(config.models.as_slice(), std::slice::from_ref(&entry));
        assert_eq!(entry.format, ModelFormat::Vrm);
        assert_eq!(entry.pet_mode, crate::PetMode::Pixel);
        assert_eq!(entry.default_motion, "wave");
        assert_eq!(entry.default_expression, "smile");
        assert_eq!(config.click_motion_actions["head"].motion, "tap");
        assert_eq!(
            entry.extras["pixel_path"],
            json!(Path::new("assets").join("pixels").join("愛音.webp"))
        );
        assert_eq!(entry.window_placement.x, -1);
        assert_eq!(entry.window_placement.y, -36);
        assert_eq!(entry.window_placement.width, 400);
        assert_eq!(entry.window_placement.height, 500);
        assert_eq!(config.extras["moc3_leg_crop_enabled"], true);
        assert_eq!(config.extras["moc3_visible_height"], 550);
        assert!(!config.extras.contains_key("llm_api_profiles"));
    }

    #[test]
    fn malformed_fields_do_not_reset_other_display_placement_or_action_settings() {
        let raw = json!({
            "fps": 500,
            "show_fps": "invalid",
            "opacity": 0.0,
            "live2d_mutual_gaze_enabled": true,
            "click_motion_actions": {"head": {"motion": "global"}},
            "models": [null, {
                "character": "taki", "costume": "casual", "window_x": 99, "pet_mode": [],
                "window_placement": {"x": -340, "y": 40, "width": "bad", "screen_name": "left"},
                "default_motion": "idle", "click_motion_actions": false
            }]
        });
        let (config, entry) = translate(&raw, "taki", "casual", "model.json");
        assert_eq!(config.fps, 240);
        assert_eq!(config.opacity, 0.05);
        assert!(!config.show_fps);
        assert!(config.live2d_mutual_gaze_enabled);
        assert_eq!(config.click_motion_actions["head"].motion, "global");
        assert_eq!(entry.pet_mode, crate::PetMode::Live2d);
        assert_eq!(entry.default_motion, "idle");
        assert_eq!(entry.window_placement.x, -340);
        assert_eq!(entry.window_placement.y, 40);
        assert_eq!(
            entry.window_placement.width,
            crate::Placement::default().width
        );
        assert_eq!(entry.window_placement.screen_name, "left");
    }
}

#[test]
fn pixel_placement_never_overwrites_live2d() {
    let raw = json!({"character":"arisa","costume":"a","pet_mode":"pixel","pixel_window_y":77,
        "models":[{"character":"arisa","costume":"a","window_x":150,"pixel_window_x":37}]});
    let (_, mut entry) = project_role(
        raw.as_object().unwrap(),
        "arisa",
        "a",
        "a",
        Path::new("assets"),
    );
    assert_eq!(
        (entry.active_placement().x, entry.active_placement().y),
        (37, 77)
    );
    let mut moved = entry.active_placement().clone();
    moved.x = -400;
    entry.record_position(moved);
    assert_eq!(entry.pixel_window_x, -400);
    assert_eq!(entry.window_placement.x, 150);
}
