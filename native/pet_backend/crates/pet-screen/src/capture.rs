use crate::{platform, Error, Layout, Result, Snapshot};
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
        let before = backend.layout()?.map(Layout::checked).transpose()?;
        let pixels = backend.grab(before.as_ref())?;
        if backend.layout()?.map(Layout::checked).transpose()? != before {
            return Err(Error::DesktopChanged);
        }
        Self::from_rgb(before, pixels, limit)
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
