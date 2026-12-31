//! Resolve stable settings identifiers without confusing names that occur
//! in both the regular and optional Re LIVE! collections.
use std::{collections::BTreeMap, sync::LazyLock};

pub const REVUE: &str = "revue_starlight_models";

// Embedded release data, validated against the settings catalog at build
// verification. Borrow keys and stems from the binary for all windows.
static PACKS: LazyLock<BTreeMap<&'static str, &'static str>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("revue.json")).expect("invalid embedded Re LIVE! table")
});

pub fn pack(id: &str) -> (&'static str, &str) {
    match PACKS.get(id) {
        Some(stem) => (REVUE, stem),
        None => ("models", id),
    }
}

/// Only interpret an unprefixed stem inside the optional collection directory.
pub fn revue_id(stem: &str) -> Option<&'static str> {
    PACKS
        .iter()
        .find_map(|(&id, &name)| (id == stem || name == stem).then_some(id))
}

#[test]
fn collection_round_trip() {
    assert_eq!(PACKS.len(), 32);
    for (&id, &stem) in PACKS.iter() {
        assert_eq!(pack(id), (REVUE, stem));
        assert_eq!(pack(stem), ("models", stem));
        assert_eq!(revue_id(stem), Some(id));
        assert_eq!(revue_id(id), Some(id));
    }
    assert_eq!(revue_id("rs_000"), None);
    assert_eq!(pack("rui"), ("models", "rui"));
}
