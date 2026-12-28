//! Configuration schema, defaults, validation, atomic persistence, and the
//! patch/apply-level routing used by the settings window.
//!
//! The Python application saves its shared settings document through
//! [`AppConfigTransaction`]. The native pet uses a read-only role projection.

mod app_store;
mod click;
mod config;
pub mod normalize;
pub mod package;
mod patch;
pub mod paths;
mod presets;
mod role;
mod store;

/// Current `config.json` document version.
pub const SCHEMA_VERSION: u32 = 1;

pub use app_store::{merge_app_document, AppConfigSnapshots, AppConfigTransaction};
pub use click::{default_click_actions, ClickAction, ClickProfile, ClickRegion, CLICK_REGIONS};
pub use config::{
    Config, DarkTheme, Live2dQuality, ModelEntry, ModelFormat, ModelPickerState, PetMode,
    Placement, WindowPlacement,
};
pub use patch::{apply_level_for, ApplyLevel, SettingsPatch};
pub use paths::{about_lines, Paths};
pub use presets::{
    is_builtin_name, preset, preset_names, Preset, PresetMode, PRESETS, PRESET_NAMES,
};
pub use role::project_role;
pub use store::{
    apply_patch, cleanup_app_temp_files, load_config, save_config, ConfigError, LoadOutcome,
    SaveOutcome,
};

/// Range-clamp helpers shared by validation and the settings UI.
pub mod bounds {
    /// Allowed FPS range (spec §3.2: slider 30–240, step 10).
    pub const FPS_MIN: u32 = 30;
    /// Upper FPS bound.
    pub const FPS_MAX: u32 = 240;
    /// FPS step.
    pub const FPS_STEP: u32 = 10;
    /// Opacity is stored as 0.2–1.0 (spec §2.1: below 20% the pet can no longer be clicked).
    pub const OPACITY_MIN: f32 = 0.2;
    /// Fully opaque.
    pub const OPACITY_MAX: f32 = 1.0;
    /// Legacy unset value, resolved to the default model zoom.
    pub const SCALE_UNSET: u32 = 0;
    /// Default model zoom; screen DPI is applied separately by the window layout.
    pub const SCALE_DEFAULT: u32 = 100;
    /// Minimum explicit model scale in percent.
    pub const SCALE_MIN: u32 = 25;
    /// Maximum model scale in percent.
    pub const SCALE_MAX: u32 = 500;
    /// Alpha threshold used by CPU hit testing (0–255).
    pub const HIT_ALPHA_MAX: u8 = 255;
}
