use crate::{platform, Bounds, Error, Layout, Result, Snapshot};
use image::RgbImage;

/// Preserve the two clients' historical capture scopes. This does not grant
/// permission. The owner must gate every call and verify consent before use.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scope {
    Python,
    Chat,
}

pub trait Backend {
    fn layout(&self) -> Result<Option<Layout>>;
    fn grab(&self, layout: Option<&Layout>) -> Result<RgbImage>;

    fn current(&self) -> Result<Layout> {
        self.layout()?.ok_or(Error::UnsupportedPlatform)?.checked()
    }

    /// Metadata fallback for the developer binding. Input actions must use
    /// current() and a verified layout, never these untrusted dimensions.
    fn display_bounds(&self, fallback: Option<(i32, i32)>) -> Result<Bounds> {
        match (self.current(), fallback) {
            (Ok(layout), _) => Ok(layout.bounds),
            (Err(_), Some((w, h))) => Bounds::pixels(w.max(1) as u32, h.max(1) as u32),
            (Err(error), None) => Err(error),
        }
    }
}

impl Backend for Scope {
    fn layout(&self) -> Result<Option<Layout>> {
        platform::layout(*self)
    }
    fn grab(&self, layout: Option<&Layout>) -> Result<RgbImage> {
        platform::grab(*self, layout)
    }
}

/// Owned pixels never cross the language boundary. Only the layout survives
/// after encoding. Keep the capture lock around acquisition, not compression.
pub struct Frame {
    pub(crate) pixels: RgbImage,
    pub(crate) snapshot: Snapshot,
}

impl Frame {
    pub fn capture(backend: &impl Backend, limit: u32) -> Result<Self> {
        Self::capture_guarded(backend, limit, || Ok(()), std::convert::identity)
    }

    /// The owner first obtains its capture slot and checks permission. A
    /// layout probe can block. Revalidate just before reading any pixels and
    /// again before retaining them. Preserve the caller's cancellation error.
    pub fn capture_guarded<E>(
        backend: &impl Backend,
        limit: u32,
        mut check: impl FnMut() -> std::result::Result<(), E>,
        map_error: impl Fn(Error) -> E,
    ) -> std::result::Result<Self, E> {
        let layout = || backend.layout()?.map(Layout::checked).transpose();
        let before = layout().map_err(&map_error)?;
        check()?;
        let pixels = backend.grab(before.as_ref()).map_err(&map_error)?;
        check()?;
        if layout().map_err(&map_error)? != before {
            return Err(map_error(Error::DesktopChanged));
        }
        Self::from_rgb(before, pixels, limit).map_err(map_error)
    }

    pub fn from_rgb(layout: Option<Layout>, pixels: RgbImage, limit: u32) -> Result<Self> {
        let snapshot = Snapshot::new(layout, pixels.dimensions(), limit)?;
        Ok(Self { pixels, snapshot })
    }

    pub fn snapshot(&self) -> &Snapshot {
        &self.snapshot
    }
    pub fn into_pixels(self) -> RgbImage {
        self.pixels
    }
}
