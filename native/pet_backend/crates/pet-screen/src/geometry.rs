use crate::{Error, Result};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Bounds {
    pub left: i32,
    pub top: i32,
    pub width: u32,
    pub height: u32,
}

impl Bounds {
    pub fn checked(self) -> Result<Self> {
        if self.width == 0
            || self.height == 0
            || u64::from(self.width) * u64::from(self.height) > 64_000_000
            || self.left.checked_add_unsigned(self.width).is_none()
            || self.top.checked_add_unsigned(self.height).is_none()
        {
            return Err(Error::InvalidDimensions);
        }
        Ok(self)
    }

    pub fn pixels(width: u32, height: u32) -> Result<Self> {
        Self {
            left: 0,
            top: 0,
            width,
            height,
        }
        .checked()
    }

    /// Bound convolution coefficients and platform row lengths as well as area.
    /// Very thin images can stay below the pixel cap with a huge single axis.
    pub fn raster(self) -> Result<Self> {
        if self.width.max(self.height) > u16::MAX as u32 {
            return Err(Error::InvalidDimensions);
        }
        self.checked()
    }

    pub fn contains(self, x: i32, y: i32) -> bool {
        self.checked().is_ok()
            && x >= self.left
            && y >= self.top
            && x.abs_diff(self.left) < self.width
            && y.abs_diff(self.top) < self.height
    }

    pub fn corner(self, x: i32, y: i32) -> bool {
        self.contains(x, y)
            && (x == self.left || x.abs_diff(self.left) == self.width - 1)
            && (y == self.top || y.abs_diff(self.top) == self.height - 1)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Monitor {
    pub id: String,
    pub bounds: Bounds,
    pub primary: bool,
    /// 1000 = 1:1. Metadata only, OS coordinates already include the transform.
    pub scale: u32,
    pub rotation: i32,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Layout {
    /// Capture/input region. May be only the main display on macOS.
    pub bounds: Bounds,
    pub monitors: Vec<Monitor>,
}

impl Layout {
    pub fn checked(mut self) -> Result<Self> {
        self.bounds.checked()?;
        for monitor in &self.monitors {
            monitor.bounds.checked()?;
        }
        self.monitors.sort_by(|a, b| a.id.cmp(&b.id));
        Ok(self)
    }

    pub fn point(&self, x: i32, y: i32) -> Result<(i32, i32)> {
        if self.bounds.contains(x, y)
            && (self.monitors.is_empty() || self.monitors.iter().any(|m| m.bounds.contains(x, y)))
        {
            Ok((x, y))
        } else {
            Err(Error::InvalidCoordinates)
        }
    }
}

fn nearest_integer(value: f64, fallback: i64) -> i64 {
    if value.is_finite() {
        value.round_ties_even() as i64
    } else {
        fallback
    }
}

/// Preserve Python's round-to-even conversion for legacy fractional limits.
pub fn capture_limit(value: f64, fallback: u32) -> u32 {
    nearest_integer(value, fallback.into()).clamp(640, 1920) as u32
}

#[test]
fn fractional_and_nonfinite_legacy_limits_keep_round_to_even_and_clamping() {
    assert_eq!(nearest_integer(12.6, 100), 13);
    assert_eq!([2.5, 3.5, -2.5].map(|v| nearest_integer(v, 0)), [2, 4, -2]);
    for n in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN] {
        assert_eq!(capture_limit(n, 1280), 1280);
    }
    assert_eq!(capture_limit(-1., 1280), 640);
    assert_eq!(capture_limit(10000., 1280), 1920);
    assert_eq!(capture_limit(1264.5, 1280), 1264);
    assert_eq!(capture_limit(1265.5, 1280), 1266);
}

/// Keep the longest side within the configured limit. Floor the other side,
/// without losing the final pixel to floating point roundoff.
pub fn output_size(w: u32, h: u32, limit: u32) -> Result<(u32, u32)> {
    Bounds::pixels(w, h)?;
    let max = limit.clamp(640, 1920);
    let longest = w.max(h);
    if longest <= max {
        return Ok((w, h));
    }
    let axis = |n| (u64::from(n) * u64::from(max) / u64::from(longest)).max(1) as u32;
    Ok((axis(w), axis(h)))
}

/// Maps both endpoints exactly. Round ties to even like Python, using integer
/// remainders so a negative virtual origin never changes the rounding decision.
fn axis(v: i32, image: u32, desktop: u32, origin: i32) -> Result<i32> {
    if v < 0 || v as u32 >= image {
        return Err(Error::InvalidCoordinates);
    }
    let n = u64::from(v as u32) * u64::from(desktop - 1);
    let d = u64::from((image - 1).max(1));
    let (q, r) = (n / d, n % d);
    let offset = q + u64::from(2 * r > d || (2 * r == d && q % 2 == 1));
    origin
        .checked_add_unsigned(offset as u32)
        .ok_or(Error::InvalidCoordinates)
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Snapshot {
    layout: Option<Layout>,
    desktop: Bounds,
    original: (u32, u32),
    output: (u32, u32),
}

impl Snapshot {
    /// None describes a screenshot provided without trusted input geometry.
    pub fn new(layout: Option<Layout>, original: (u32, u32), limit: u32) -> Result<Self> {
        let layout = layout.map(Layout::checked).transpose()?;
        let pixels = Bounds::pixels(original.0, original.1)?.raster()?;
        Ok(Self {
            desktop: layout.as_ref().map_or(pixels, |l| l.bounds),
            layout,
            original,
            output: output_size(original.0, original.1, limit)?,
        })
    }

    pub fn desktop(&self) -> Bounds {
        self.desktop
    }
    pub fn original(&self) -> (u32, u32) {
        self.original
    }
    pub fn output(&self) -> (u32, u32) {
        self.output
    }
    pub fn layout(&self) -> Option<&Layout> {
        self.layout.as_ref()
    }

    /// A live layout is used only to invalidate the snapshot, never to
    /// recalculate its scale, origin or image dimensions.
    pub fn map(&self, x: i32, y: i32, current: &Layout) -> Result<(i32, i32)> {
        let saved = self
            .layout
            .as_ref()
            .filter(|old| *old == current)
            .ok_or(Error::DesktopChanged)?;
        let d = self.desktop;
        saved.point(
            axis(x, self.output.0, d.width, d.left)?,
            axis(y, self.output.1, d.height, d.top)?,
        )
    }
}
