//! Winit owns event dispatch and surface lifetime on both Linux backends.
//! Keep the CPU raster in premultiplied RGBA until presentation; neither the
//! Wayland XRGB path nor a default-depth X11 window would preserve its alpha.
#[path = "companion.rs"]
mod companion;
#[path = "unix.rs"]
mod unix;
#[path = "wayland.rs"]
mod wayland;
#[path = "x11.rs"]
mod x11;

pub use unix::run;
use unix::Result;
use winit::dpi::PhysicalPosition;
use winit::event_loop::{ActiveEventLoop, EventLoopBuilder};
use winit::platform::wayland::ActiveEventLoopExtWayland;
use winit::window::{Window, WindowAttributes};

use crate::host::View;

fn configure(_: &mut EventLoopBuilder<()>) {}

enum Desktop {
    Wayland(wayland::Display),
    X11(x11::Display),
}

enum Surface {
    Wayland(Box<wayland::Overlay>),
    X11(x11::Overlay),
}

impl Desktop {
    fn new(events: &ActiveEventLoop) -> Result<Self> {
        if events.is_wayland() {
            Ok(Self::Wayland(wayland::Display::new(events)?))
        } else {
            Ok(Self::X11(x11::Display::new()?))
        }
    }

    fn sample_buttons(&self) -> bool {
        matches!(self, Self::X11(_))
    }

    fn pointer(&self) -> Option<(bool, [f64; 2])> {
        if let Self::X11(x11) = self {
            x11.pointer()
        } else {
            None
        }
    }

    fn create(
        &self,
        events: &ActiveEventLoop,
        attrs: WindowAttributes,
        view: &View,
    ) -> Result<(Window, Surface)> {
        match self {
            Self::X11(x11) => {
                let (window, surface) = x11.create(events, attrs, view)?;
                Ok((window, Surface::X11(surface)))
            }
            Self::Wayland(wl) => {
                let (window, surface) = wl.create(events, attrs, view)?;
                Ok((window, Surface::Wayland(Box::new(surface))))
            }
        }
    }
}

impl Surface {
    fn show(&self, window: &Window) {
        if let Self::X11(surface) = self {
            surface.show(window)
        }
    }

    fn hide(&self, window: &Window) {
        if let Self::X11(_) = self {
            window.set_visible(false)
        }
    }

    // There is no winit hide operation for xdg_toplevel. Releasing it is
    // required to remove its input region and compositor companion record.
    fn reusable(&self) -> bool {
        matches!(self, Self::X11(_))
    }

    fn recreate(&self, view: &View) -> bool {
        matches!(self, Self::Wayland(overlay) if overlay.screen != view.placement.screen)
    }

    fn expose(&self) {
        if let Self::X11(surface) = self {
            surface.expose()
        }
    }

    fn local(&self, window: &Window, view: &View, point: PhysicalPosition<f64>) -> [f64; 2] {
        match self {
            Self::X11(_) => {
                let scale = view.placement.screen.scale;
                [point.x / scale, point.y / scale]
            }
            Self::Wayland(wl) => wl.local(window, view, point),
        }
    }

    fn global_to_local(&self, view: &View, [x, y]: [f64; 2]) -> [f64; 2] {
        let Self::X11(overlay) = self else {
            unreachable!("Wayland has no global pointer")
        };
        let scale = view.placement.screen.scale;
        [
            (x - f64::from(overlay.origin[0])) / scale,
            (y - f64::from(overlay.origin[1])) / scale,
        ]
    }

    fn present(&mut self, window: &Window, view: &View) -> Result<bool> {
        match self {
            Self::Wayland(wl) => wl.present(window, view),
            Self::X11(x11) => {
                x11.present(window, view)?;
                Ok(true)
            }
        }
    }
}

fn to_argb(src: &[u8], dst: &mut [u8]) {
    for (rgba, pixel) in src
        .as_chunks::<4>()
        .0
        .iter()
        .zip(dst.as_chunks_mut::<4>().0.iter_mut())
    {
        let argb = u32::from_be_bytes([rgba[3], rgba[0], rgba[1], rgba[2]]);
        pixel.copy_from_slice(&argb.to_ne_bytes());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserves_premultiplied_alpha() {
        let mut pixel = [0; 4];
        to_argb(&[11, 23, 60, 77], &mut pixel);
        assert_eq!(u32::from_ne_bytes(pixel), 0x4d0b173c);
    }
}
