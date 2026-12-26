//! Non-activating AppKit overlays. Desktop positions are Cocoa points measured
//! from the primary screen's *top* left, including on mixed Retina desktops.
#[path = "unix.rs"]
mod unix;
pub use unix::run;
use unix::Result;

use std::ffi::c_void;
use std::ptr::NonNull;
use std::sync::{Arc, Mutex};

use objc2::{rc::Retained, MainThreadMarker};
use objc2_app_kit::{NSEvent, NSScreen, NSView, NSWindow, NSWindowCollectionBehavior};
use objc2_core_foundation::CFRetained;
use objc2_core_graphics::{
    CGBitmapInfo, CGColorRenderingIntent, CGColorSpace, CGDataProvider, CGImage, CGImageAlphaInfo,
};
use objc2_foundation::NSPoint;
use objc2_quartz_core::{CALayer, CATransaction};
use winit::dpi::{LogicalSize, PhysicalPosition};
use winit::event_loop::{ActiveEventLoop, EventLoopBuilder};
use winit::platform::macos::{
    ActivationPolicy, EventLoopBuilderExtMacOS, WindowAttributesExtMacOS,
};
use winit::raw_window_handle::{HasWindowHandle, RawWindowHandle};
use winit::window::{Window, WindowAttributes};

use crate::{geometry::SIDE, host::View};

fn configure(builder: &mut EventLoopBuilder<()>) {
    builder
        .with_activation_policy(ActivationPolicy::Accessory)
        .with_activate_ignoring_other_apps(false);
}

struct Desktop(MainThreadMarker, Pool);

fn primary_height(mtm: MainThreadMarker) -> Option<f64> {
    Some(NSScreen::screens(mtm).firstObject()?.frame().size.height)
}

impl Desktop {
    fn new(_: &ActiveEventLoop) -> Result<Self> {
        Ok(Self(
            MainThreadMarker::new().ok_or("AppKit must run on the main thread")?,
            Arc::default(),
        ))
    }

    fn sample_buttons(&self) -> bool {
        true
    }

    fn pointer(&self) -> Option<(bool, [f64; 2])> {
        let p = NSEvent::mouseLocation();
        Some((
            NSEvent::pressedMouseButtons() & 7 != 0,
            [p.x, primary_height(self.0)? - p.y],
        ))
    }

    fn create(
        &self,
        events: &ActiveEventLoop,
        attrs: WindowAttributes,
        _: &View,
    ) -> Result<(Window, Surface)> {
        let window = events.create_window(
            attrs
                .with_inner_size(LogicalSize::new(SIDE, SIDE))
                .with_has_shadow(false)
                .with_accepts_first_mouse(true),
        )?;
        let RawWindowHandle::AppKit(handle) = window.window_handle()?.as_raw() else {
            return Err("missing AppKit window handle".into());
        };
        // SAFETY: winit owns the NSView, this function is on its main thread
        // and the window is kept alive until after Surface is dropped.
        let view = unsafe { handle.ns_view.cast::<NSView>().as_ref() };
        let native = view.window().ok_or("missing NSWindow")?;
        native.setHidesOnDeactivate(false);
        native.setCollectionBehavior(
            NSWindowCollectionBehavior::CanJoinAllSpaces
                | NSWindowCollectionBehavior::FullScreenAuxiliary
                | NSWindowCollectionBehavior::Stationary
                | NSWindowCollectionBehavior::IgnoresCycle,
        );
        view.setWantsLayer(true);
        let root = view.layer().ok_or("missing AppKit content layer")?;
        let layer = CALayer::new();
        layer.setGeometryFlipped(true);
        root.addSublayer(&layer);
        let surface = Surface {
            native,
            root,
            layer,
            mtm: self.0,
            origin: None,
            rgb: CGColorSpace::new_device_rgb().ok_or("RGB color space unavailable")?,
            pool: self.1.clone(),
        };
        Ok((window, surface))
    }
}

type Pool = Arc<Mutex<Vec<Vec<u8>>>>;

// CoreAnimation may hold on to the previous frame asynchronously. Only
// recycle a backing store once its CGImage has actually released it.
struct Frame {
    bytes: Vec<u8>,
    pool: Pool,
}

unsafe extern "C-unwind" fn recycle(info: *mut c_void, _: NonNull<c_void>, _: usize) {
    // SAFETY: ownership was transferred to the data provider just once below.
    let Frame { bytes, pool } = *unsafe { Box::from_raw(info.cast::<Frame>()) };
    if let Ok(mut free) = pool.lock() {
        if free.len() < 3 {
            free.push(bytes);
        }
    };
}

struct Surface {
    native: Retained<NSWindow>,
    root: Retained<CALayer>,
    layer: Retained<CALayer>,
    mtm: MainThreadMarker,
    origin: Option<[i32; 2]>,
    pool: Pool,
    rgb: CFRetained<CGColorSpace>,
}

impl Surface {
    fn show(&self, _: &Window) {
        self.native.orderFrontRegardless();
    }
    fn hide(&mut self, _: &Window) {
        self.native.orderOut(None);
        self.origin = None;
        // SAFETY: nil removes the cached CGImage from the layer.
        unsafe { self.layer.setContents(None) }
    }
    fn recreate(&self, _: &View) -> bool {
        false
    }
    fn reusable(&self) -> bool {
        true
    }
    fn expose(&self) {}

    fn local(&self, window: &Window, _: &View, point: PhysicalPosition<f64>) -> [f64; 2] {
        let point = point.to_logical::<f64>(window.scale_factor());
        [point.x, point.y]
    }

    fn global_to_local(&self, view: &View, [x, y]: [f64; 2]) -> [f64; 2] {
        [
            x - f64::from(view.placement.x),
            y - f64::from(view.placement.y),
        ]
    }

    fn present(&mut self, _: &Window, view: &View) -> Result<bool> {
        let placement = &view.placement;
        let origin = [placement.x, placement.y];
        if self.origin != Some(origin) {
            let top = primary_height(self.mtm).ok_or("missing primary screen")?;
            self.native.setFrameTopLeftPoint(NSPoint::new(
                placement.x.into(),
                top - f64::from(placement.y),
            ));
            self.origin = Some(origin);
        }
        let mut bytes = self
            .pool
            .lock()
            .ok()
            .and_then(|mut pool| pool.pop())
            .unwrap_or_default();
        bytes.clone_from(&view.pixels);
        let ptr = bytes.as_ptr();
        let size = bytes.len();
        let info = Box::into_raw(Box::new(Frame {
            bytes,
            pool: self.pool.clone(),
        }));
        // SAFETY: the provider owns Frame until recycle; the Vec cannot be
        // modified while CoreGraphics is reading from it.
        let Some(provider) =
            (unsafe { CGDataProvider::with_data(info.cast(), ptr.cast(), size, Some(recycle)) })
        else {
            // SAFETY: no data provider took ownership of this frame.
            drop(unsafe { Box::from_raw(info) });
            return Err("CoreGraphics data provider unavailable".into());
        };
        let width = placement.size as usize;
        // SAFETY: tightly packed premultiplied RGBA8, no decode table.
        let image = unsafe {
            CGImage::new(
                width,
                width,
                8,
                32,
                width * 4,
                Some(&self.rgb),
                CGBitmapInfo(CGImageAlphaInfo::PremultipliedLast.0),
                Some(&provider),
                std::ptr::null(),
                false,
                CGColorRenderingIntent::RenderingIntentDefault,
            )
        }
        .ok_or("could not create menu CGImage")?;

        // Suppress CALayer's default implicit fade. Slint already produced the
        // exact opacity and geometry for this monotonic timestamp.
        CATransaction::begin();
        CATransaction::setDisableActions(true);
        self.layer.setFrame(self.root.bounds());
        self.layer.setContentsScale(placement.screen.scale);
        // SAFETY: CALayer accepts and retains CGImage as its contents.
        unsafe { self.layer.setContents(Some(image.as_ref())) }
        CATransaction::commit();
        Ok(true)
    }
}
