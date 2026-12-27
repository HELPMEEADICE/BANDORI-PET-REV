//! Capture only the main display. Quartz events use points, while the returned
//! image can have twice as many pixels per axis on a Retina display.
use crate::{Bounds, Error, Layout, Monitor, Result, Scope};
use core_graphics::{
    access::ScreenCaptureAccess,
    base::{kCGBitmapByteOrder32Big, kCGImageAlphaNoneSkipLast},
    color_space::{kCGColorSpaceSRGB, CGColorSpace},
    context::CGContext,
    display::CGDisplay,
    geometry::{CGPoint, CGRect, CGSize},
    image::CGImage,
    sys::{CGColorSpaceRef, CGContextRef},
};
use foreign_types::ForeignType;
use image::RgbImage;
use std::ffi::c_void;

pub(crate) fn layout(_: Scope) -> Result<Option<Layout>> {
    let main = CGDisplay::main();
    let mut monitors = Vec::new();
    for id in CGDisplay::active_displays().map_err(|_| Error::CaptureUnavailable)? {
        let display = CGDisplay::new(id);
        let rect = display.bounds();
        let bounds = Bounds {
            left: rect.origin.x as i32,
            top: rect.origin.y as i32,
            width: rect.size.width as u32,
            height: rect.size.height as u32,
        }
        .checked()?;
        let mode = display.display_mode().ok_or(Error::DesktopChanged)?;
        let scale = (mode.pixel_width() as f64 * 1000.0 / mode.width() as f64).round();
        if !scale.is_finite() || scale < 1.0 {
            return Err(Error::InvalidDimensions);
        }
        monitors.push(Monitor {
            id: id.to_string(),
            bounds,
            primary: id == main.id,
            scale: scale as u32,
            rotation: display.rotation().round() as i32,
        });
    }
    let bounds = monitors
        .iter()
        .find(|m| m.primary)
        .ok_or(Error::DesktopChanged)?
        .bounds;
    Ok(Some(Layout { bounds, monitors }))
}

pub(crate) fn grab(_: Scope, layout: Option<&Layout>) -> Result<RgbImage> {
    let main = CGDisplay::main();
    let expected = layout.and_then(|l| l.monitors.iter().find(|m| m.primary));
    if expected.is_none_or(|m| m.id != main.id.to_string()) {
        return Err(Error::DesktopChanged);
    }
    // Do not prompt or try another backend if the OS denies capture.
    if !ScreenCaptureAccess.preflight() {
        return Err(Error::PermissionDenied);
    }
    let image = main.image().ok_or(Error::CaptureUnavailable)?;
    if !ScreenCaptureAccess.preflight() {
        return Err(Error::PermissionDenied);
    }
    to_rgb(&image)
}

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGBitmapContextCreate(
        data: *mut c_void,
        width: usize,
        height: usize,
        bits_per_component: usize,
        bytes_per_row: usize,
        space: CGColorSpaceRef,
        bitmap_info: u32,
    ) -> CGContextRef;
}

const RGBX: u32 = kCGBitmapByteOrder32Big | kCGImageAlphaNoneSkipLast;

fn to_rgb(image: &CGImage) -> Result<RgbImage> {
    let (w, h) = (image.width(), image.height());
    let pixels = Bounds::pixels(
        w.try_into().map_err(|_| Error::InvalidDimensions)?,
        h.try_into().map_err(|_| Error::InvalidDimensions)?,
    )?
    .raster()?;
    // Normalize channel order, row padding and color space, including wide-gamut
    // displays. The crate's bitmap constructor panics on allocation failure.
    let mut data = vec![0_u8; w * h * 4];
    // SAFETY: sRGB is a system constant. The checked buffer has h rows of 4*w
    // bytes and remains exclusively owned by the context until its drop.
    unsafe {
        let space =
            CGColorSpace::create_with_name(kCGColorSpaceSRGB).ok_or(Error::CaptureUnavailable)?;
        let ctx = CGBitmapContextCreate(
            data.as_mut_ptr().cast(),
            w,
            h,
            8,
            w * 4,
            space.as_ptr(),
            RGBX,
        );
        if ctx.is_null() {
            return Err(Error::CaptureUnavailable);
        }
        let context = CGContext::from_ptr(ctx);
        let rect = CGRect::new(&CGPoint::default(), &CGSize::new(w as f64, h as f64));
        context.draw_image(rect, image);
    }
    for i in 0..w * h {
        data.copy_within(4 * i..4 * i + 3, 3 * i);
    }
    data.truncate(w * h * 3);
    RgbImage::from_raw(pixels.width, pixels.height, data).ok_or(Error::InvalidDimensions)
}

#[cfg(test)]
mod tests {
    use super::*;
    use core_graphics::data_provider::CGDataProvider;
    use std::sync::Arc;

    #[test]
    fn quartz_converts_padded_rows_without_flipping_them() {
        let data = CGDataProvider::from_buffer(Arc::new(vec![
            255u8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 0, 0, 0, 0, 0,
        ]));
        // SAFETY: this immutable constant is supplied by CoreGraphics.
        let space = CGColorSpace::create_with_name(unsafe { kCGColorSpaceSRGB }).unwrap();
        let image = CGImage::new(1, 2, 8, 32, 8, &space, RGBX, &data, false, 0);
        assert_eq!(to_rgb(&image).unwrap().into_raw(), [255, 0, 0, 0, 0, 255]);
    }
}
