//! The settings process uses the same preset catalogue and name matcher as the pet.
use std::collections::BTreeMap;

use pet_config::{ClickAction, PresetMode, CLICK_REGIONS, PRESETS};
use pet_input::matching::{
    expand_preset, resolve_expression_by_tag, resolve_motion_by_tag, resolve_preset,
};
use pet_util::Rng;
use serde_json::{json, Map, Value};

pub fn presets() -> Value {
    PRESETS
        .iter()
        .map(|preset| {
            let tags = match preset.mode {
                PresetMode::Random => json!({"__mode__": "random"}),
                _ => preset
                    .tags
                    .iter()
                    .map(|&(key, tag)| (key.to_owned(), json!(tag)))
                    .collect(),
            };
            json!({
                "name": preset.name,
                "i18n_key": format!("SettingsWindow.click_motion_profile_preset_{}", preset.name),
                "is_builtin": true,
                "tags": tags,
            })
        })
        .collect()
}

pub fn resolve(
    name: &str,
    tags: Option<&BTreeMap<String, String>>,
    character: &str,
    motions: &[String],
    expressions: &[String],
) -> Value {
    let mut rng = Rng::from_entropy();
    let mut actions = match tags {
        None => resolve_preset(name, motions, expressions, character, &mut rng),
        Some(tags) => {
            let mode = if tags.get("__mode__").is_some_and(|v| v == "random") {
                PresetMode::Random
            } else {
                PresetMode::Tags
            };
            expand_preset(
                mode,
                |region| tags.get(region.key()).map(String::as_str),
                motions,
                expressions,
                character,
                &mut rng,
            )
        }
    };
    // Python iterates actions in settings display order.
    Value::Object(
        CLICK_REGIONS
            .into_iter()
            .filter_map(|region| {
                let key = region.key();
                actions
                    .remove(key)
                    .map(|action| (key.to_owned(), json!(action)))
            })
            .collect::<Map<_, _>>(),
    )
}

pub fn resolve_tag(
    tag: &str,
    character: &str,
    motions: &[String],
    expressions: &[String],
) -> Value {
    let mut rng = Rng::from_entropy();
    // The standalone Python helper treats an empty prefix as matching every name.
    let action = if tag.is_empty() {
        ClickAction::new(
            rng.pick(motions).cloned().unwrap_or_default(),
            expressions.first().cloned().unwrap_or_default(),
        )
    } else {
        ClickAction::new(
            resolve_motion_by_tag(tag, motions, character, &mut rng),
            resolve_expression_by_tag(tag, expressions, character),
        )
    };
    json!(action)
}
