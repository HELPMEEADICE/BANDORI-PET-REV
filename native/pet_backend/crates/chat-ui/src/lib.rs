//! The chat processes share Slint definitions but own their state independently.
pub use slint;
slint::include_modules!();
pub mod avatars;
