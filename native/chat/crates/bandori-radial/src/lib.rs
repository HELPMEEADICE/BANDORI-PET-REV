//! Radial menu layout, interaction and software composition.
pub mod animation;
mod chat;
mod emoji;
pub mod geometry;
pub mod host;
pub mod ipc;
mod paint;
#[cfg(target_os = "linux")]
#[path = "platform/linux.rs"]
pub mod platform;
#[cfg(target_os = "macos")]
#[path = "platform/macos.rs"]
pub mod platform;
#[cfg(windows)]
#[path = "platform/windows.rs"]
pub mod platform;
pub mod render;
