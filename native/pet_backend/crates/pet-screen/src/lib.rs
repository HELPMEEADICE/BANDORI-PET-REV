//! Desktop snapshots for the native chat and Python screen consumers.
//! The caller owns authorization, cancellation and the lifetime of each session.
mod geometry;
pub use geometry::{output_size, Bounds, Layout, Monitor, Snapshot};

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
