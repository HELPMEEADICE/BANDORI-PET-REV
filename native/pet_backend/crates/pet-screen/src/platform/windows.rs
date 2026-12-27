//! The virtual desktop, its bitmap and the input target all use physical pixels.
use crate::{Bounds, Error, Layout, Monitor, Result, Scope};
use image::RgbImage;
use windows::{
    core::{BOOL, PCWSTR},
    Win32::{
        Foundation::{ERROR_ACCESS_DENIED, LPARAM, RECT},
        Graphics::Gdi::*,
        UI::{HiDpi::*, Shell::GetScaleFactorForMonitor, WindowsAndMessaging::*},
    },
};

struct RestoreDpi(DPI_AWARENESS_CONTEXT);

impl Drop for RestoreDpi {
    fn drop(&mut self) {
        // SAFETY: this is the context returned for the same thread on entry.
        unsafe { SetThreadDpiAwarenessContext(self.0) };
    }
}

/// Keep the host's process policy and restore the calling thread even on error.
pub fn with_physical_pixels<T>(f: impl FnOnce() -> T) -> Result<T> {
    // SAFETY: this predefined context is local to the calling thread. Only
    // NULL signals failure. -1 is a valid previous (DPI-unaware) context.
    let previous = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE) };
    if previous.0.is_null() {
        return Err(Error::CaptureUnavailable);
    }
    let _restore = RestoreDpi(previous);
    Ok(f())
}

fn monitor_info(handle: HMONITOR) -> Option<Monitor> {
    let mut info = MONITORINFOEXW::default();
    info.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
    let mut mode = DEVMODEW {
        dmSize: size_of::<DEVMODEW>() as u16,
        ..Default::default()
    };
    // SAFETY: both initialized structures have their full sizes, and szDevice
    // is the system-provided, nul-terminated device name for this monitor.
    let scale = unsafe {
        if !GetMonitorInfoW(handle, std::ptr::from_mut(&mut info).cast()).as_bool()
            || !EnumDisplaySettingsW(
                PCWSTR(info.szDevice.as_ptr()),
                ENUM_CURRENT_SETTINGS,
                &mut mode,
            )
            .as_bool()
        {
            return None;
        }
        GetScaleFactorForMonitor(handle).ok()?.0
    };
    let rect = info.monitorInfo.rcMonitor;
    let end = info.szDevice.iter().position(|&c| c == 0)?;
    if scale <= 0 {
        return None;
    }
    let rotation = if mode.dmFields.contains(DM_DISPLAYORIENTATION) {
        // SAFETY: DM_DISPLAYORIENTATION identifies the display union member.
        match unsafe { mode.Anonymous1.Anonymous2.dmDisplayOrientation } {
            DMDO_DEFAULT => 0,
            DMDO_90 => 90,
            DMDO_180 => 180,
            DMDO_270 => 270,
            _ => return None,
        }
    } else {
        0
    };
    Some(Monitor {
        id: String::from_utf16_lossy(&info.szDevice[..end]),
        bounds: Bounds {
            left: rect.left,
            top: rect.top,
            width: u32::try_from(rect.right.checked_sub(rect.left)?).ok()?,
            height: u32::try_from(rect.bottom.checked_sub(rect.top)?).ok()?,
        }
        .checked()
        .ok()?,
        primary: info.monitorInfo.dwFlags & MONITORINFOF_PRIMARY != 0,
        scale: (scale as u32).checked_mul(10)?,
        rotation,
    })
}

unsafe extern "system" fn collect_monitor(
    handle: HMONITOR,
    _: HDC,
    _: *mut RECT,
    data: LPARAM,
) -> BOOL {
    let Some(monitor) = monitor_info(handle) else {
        return BOOL(0);
    };
    // SAFETY: EnumDisplayMonitors calls synchronously with the exclusive
    // pointer passed by layout. A failed monitor invalidates the entire list.
    unsafe { &mut *(data.0 as *mut Vec<Monitor>) }.push(monitor);
    BOOL(1)
}

pub(crate) fn layout(_: Scope) -> Result<Option<Layout>> {
    with_physical_pixels(|| {
        let mut monitors: Vec<Monitor> = Vec::new();
        let data = LPARAM(std::ptr::from_mut(&mut monitors) as isize);
        // SAFETY: the vector outlives enumeration. Metrics take no pointers.
        let bounds = unsafe {
            if !EnumDisplayMonitors(None, None, Some(collect_monitor), data).as_bool()
                || monitors.is_empty()
            {
                return Err(Error::CaptureUnavailable);
            }
            Bounds {
                left: GetSystemMetrics(SM_XVIRTUALSCREEN),
                top: GetSystemMetrics(SM_YVIRTUALSCREEN),
                width: GetSystemMetrics(SM_CXVIRTUALSCREEN) as u32,
                height: GetSystemMetrics(SM_CYVIRTUALSCREEN) as u32,
            }
        }
        .checked()?;
        Ok(Some(Layout { bounds, monitors }))
    })?
}

struct ScreenDc(HDC);

impl ScreenDc {
    fn acquire() -> Result<Self> {
        // SAFETY: NULL requests the screen DC. Drop releases it on this thread.
        let dc = unsafe { GetDC(None) };
        if dc.is_invalid() {
            return Err(Error::CaptureUnavailable);
        }
        Ok(Self(dc))
    }
}

impl Drop for ScreenDc {
    fn drop(&mut self) {
        // SAFETY: paired with GetDC(None) on the same thread.
        unsafe { ReleaseDC(None, self.0) };
    }
}

struct Surface {
    dc: HDC,
    bitmap: HBITMAP,
    old: HGDIOBJ,
}

impl Surface {
    fn new(source: HDC, width: i32, height: i32) -> Result<Self> {
        // SAFETY: the source DC stays valid during allocation. Drop handles
        // partially initialized surfaces as well as early exits after BitBlt.
        unsafe {
            let mut surface = Self {
                dc: CreateCompatibleDC(Some(source)),
                bitmap: HBITMAP::default(),
                old: HGDIOBJ::default(),
            };
            if surface.dc.is_invalid() {
                return Err(Error::CaptureUnavailable);
            }
            surface.bitmap = CreateCompatibleBitmap(source, width, height);
            if surface.bitmap.is_invalid() {
                return Err(Error::CaptureUnavailable);
            }
            surface.old = SelectObject(surface.dc, surface.bitmap.into());
            if surface.old.is_invalid() {
                return Err(Error::CaptureUnavailable);
            }
            Ok(surface)
        }
    }

    fn deselect(&mut self) -> Result<()> {
        // SAFETY: old is the object replaced by SelectObject on this DC.
        if !self.old.is_invalid() {
            if unsafe { SelectObject(self.dc, self.old) }.is_invalid() {
                return Err(Error::CaptureUnavailable);
            }
            self.old = HGDIOBJ::default();
        }
        Ok(())
    }
}

impl Drop for Surface {
    fn drop(&mut self) {
        let _ = self.deselect();
        // SAFETY: release the memory DC first so no bitmap remains selected
        // even in the exceptional case where deselection failed.
        unsafe {
            if !self.dc.is_invalid() {
                let _ = DeleteDC(self.dc);
            }
            if !self.bitmap.is_invalid() {
                let _ = DeleteObject(self.bitmap.into());
            }
        }
    }
}

fn read_pixels(source: HDC, bounds: Bounds, op: ROP_CODE) -> Result<RgbImage> {
    let b = bounds.raster()?;
    let (w, h) = (b.width as i32, b.height as i32);
    // A top-down, 24-bit DIB fits in the final RGB allocation plus at most
    // three alignment bytes per row. The area limit also bounds stride * h.
    let row = b.width as usize * 3;
    let stride = (row + 3) & !3;
    let len = stride * b.height as usize;
    let mut pixels = Vec::new();
    pixels
        .try_reserve_exact(len)
        .map_err(|_| Error::CaptureUnavailable)?;
    pixels.resize(len, 0u8);
    let mut surface = Surface::new(source, w, h)?;
    let mut info = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h,
            biPlanes: 1,
            biBitCount: 24,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };
    // SAFETY: both DCs are live. The bitmap is detached before GetDIBits
    // writes exactly h DWORD-aligned rows into the allocation above.
    unsafe {
        BitBlt(surface.dc, 0, 0, w, h, Some(source), b.left, b.top, op).map_err(|e| {
            if e.code() == ERROR_ACCESS_DENIED.to_hresult() {
                Error::PermissionDenied
            } else {
                Error::CaptureUnavailable
            }
        })?;
        surface.deselect()?;
        if GetDIBits(
            surface.dc,
            surface.bitmap,
            0,
            b.height,
            Some(pixels.as_mut_ptr().cast()),
            &mut info,
            DIB_RGB_COLORS,
        ) != h
        {
            return Err(Error::CaptureUnavailable);
        }
    }
    drop(surface);
    if stride != row {
        for y in 1..b.height as usize {
            pixels.copy_within(y * stride..y * stride + row, y * row);
        }
        pixels.truncate(row * b.height as usize);
    }
    for pixel in pixels.chunks_exact_mut(3) {
        pixel.swap(0, 2);
    }
    RgbImage::from_raw(b.width, b.height, pixels).ok_or(Error::InvalidDimensions)
}

pub(crate) fn grab(scope: Scope, layout: Option<&Layout>) -> Result<RgbImage> {
    let bounds = layout.ok_or(Error::CaptureUnavailable)?.bounds;
    // Only chat previously included layered windows. Preserve ImageGrab's
    // default exclusion for Python, including automatic screen awareness.
    let op = match scope {
        Scope::Python => SRCCOPY,
        Scope::Chat => SRCCOPY | CAPTUREBLT,
    };
    with_physical_pixels(|| {
        let screen = ScreenDc::acquire()?;
        read_pixels(screen.0, bounds, op)
    })?
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::{
        Foundation::COLORREF,
        System::Threading::{GetCurrentProcess, GetGuiResources, GR_GDIOBJECTS},
    };

    #[test]
    fn restores_host_dpi_even_when_the_operation_fails() {
        // SAFETY: only this test thread's DPI context is modified.
        unsafe {
            let _restore = RestoreDpi(SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_UNAWARE));
            let result = with_physical_pixels(|| {
                assert!(AreDpiAwarenessContextsEqual(
                    GetThreadDpiAwarenessContext(),
                    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE,
                )
                .as_bool());
                Err::<(), _>(Error::CaptureUnavailable)
            });
            assert!(result.unwrap().is_err());
            assert!(AreDpiAwarenessContextsEqual(
                GetThreadDpiAwarenessContext(),
                DPI_AWARENESS_CONTEXT_UNAWARE,
            )
            .as_bool());
        }
    }

    #[test]
    fn synthetic_memory_dc_respects_padding_color_order_and_releases_handles() {
        // Only the display format is borrowed. All reads use a private bitmap.
        let screen = ScreenDc::acquire().unwrap();
        let source = Surface::new(screen.0, 4, 2).unwrap();
        let counts = || unsafe { GetGuiResources(GetCurrentProcess(), GR_GDIOBJECTS) };
        for x in 0..4 {
            // SAFETY: both rows are inside the selected 4x2 memory bitmap.
            unsafe {
                assert!(SetPixelV(source.dc, x, 0, COLORREF(0xff)).as_bool());
                assert!(SetPixelV(source.dc, x, 1, COLORREF(0xff0000)).as_bool());
            }
        }
        let before = counts();
        for i in 0..100 {
            let width = i % 4 + 1;
            let bounds = Bounds {
                left: 0,
                top: 0,
                width,
                height: 2,
            };
            let image = read_pixels(source.dc, bounds, SRCCOPY).unwrap();
            for x in 0..width {
                assert_eq!(image[(x, 0)].0, [255, 0, 0]);
                assert_eq!(image[(x, 1)].0, [0, 0, 255]);
            }
        }
        assert_eq!(counts(), before);
    }

    #[test]
    #[ignore = "manual release benchmark on private bitmaps"]
    fn benchmark_memory_dc() {
        use std::time::Instant;

        let screen = ScreenDc::acquire().unwrap();
        for (w, h) in [
            (1920, 1080),
            (2560, 1440),
            (3840, 2160),
            (1080, 1920),
            (4480, 1440),
        ] {
            let bounds = Bounds::pixels(w, h).unwrap();
            let source = Surface::new(screen.0, w as i32, h as i32).unwrap();
            // SAFETY: initialize the complete private bitmap. No BitBlt source
            // in this test is a desktop DC.
            unsafe {
                assert!(PatBlt(source.dc, 0, 0, w as i32, h as i32, WHITENESS).as_bool());
            }
            for _ in 0..3 {
                let rgb = read_pixels(source.dc, bounds, SRCCOPY).unwrap();
                assert_eq!(rgb[(w - 1, h - 1)].0, [255; 3]);
            }
            let mut samples = [0_u128; 30];
            for us in &mut samples {
                let start = Instant::now();
                let rgb = read_pixels(source.dc, bounds, SRCCOPY).unwrap();
                *us = start.elapsed().as_micros();
                assert_eq!(rgb.dimensions(), (w, h));
            }
            samples.sort_unstable();
            println!(
                "{w}x{h} GDI memory DC us median={} p95={}",
                (samples[14] + samples[15]) as f64 / 2.0,
                samples[28]
            );
        }
    }
}
