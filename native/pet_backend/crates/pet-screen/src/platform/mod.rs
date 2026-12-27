#[cfg(windows)]
mod windows;
#[cfg(windows)]
pub use windows::with_physical_pixels;
#[cfg(windows)]
pub(crate) use windows::{grab, layout};

#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "linux")]
pub use linux::local_x11;
#[cfg(target_os = "linux")]
pub(crate) use linux::{grab, layout};

#[cfg(target_os = "macos")]
mod macos;
#[cfg(target_os = "macos")]
pub(crate) use macos::{grab, layout};

#[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
pub(crate) fn layout(_: crate::Scope) -> crate::Result<Option<crate::Layout>> {
    Err(crate::Error::UnsupportedPlatform)
}
#[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
pub(crate) fn grab(_: crate::Scope, _: Option<&crate::Layout>) -> crate::Result<image::RgbImage> {
    Err(crate::Error::UnsupportedPlatform)
}
