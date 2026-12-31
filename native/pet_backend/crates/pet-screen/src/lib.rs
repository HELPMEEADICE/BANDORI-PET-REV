//! Desktop snapshots for the native chat, screen awareness and developer probes.
//! The caller owns authorization, cancellation and the lifetime of each session.
mod capture;
mod encoding;
pub use encoding::{Encoded, Prepared};
mod geometry;
mod platform;
mod safety;
pub use capture::{Backend, Frame, Scope};
pub use geometry::{capture_limit, output_size, Bounds, Layout, Monitor, Snapshot};
#[cfg(target_os = "linux")]
pub use platform::local_x11;
#[cfg(windows)]
pub use platform::with_physical_pixels;
pub use safety::{capture_safety, Evidence};

pub type Result<T> = std::result::Result<T, Error>;

/// Safe to show without arbitrary OS diagnostics or pixel contents.
#[derive(Clone, Copy, Debug, PartialEq, Eq, thiserror::Error)]
pub enum Error {
    #[error("Screen capture unavailable")]
    CaptureUnavailable,
    #[error("Screen capture permission denied")]
    PermissionDenied,
    #[error("Invalid screen dimensions")]
    InvalidDimensions,
    #[error("Coordinates outside the screen")]
    InvalidCoordinates,
    #[error("Screen encoding failed")]
    EncodingFailed,
    #[error("Screen capture unsupported in this session")]
    UnsupportedPlatform,
    #[error("Desktop changed. Take a new screenshot.")]
    DesktopChanged,
}
