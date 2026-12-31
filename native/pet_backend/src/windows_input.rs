//! Keep the client point belonging to WM_RBUTTONUP itself. Winit's MouseInput
//! carries no position. Releasing capture can deliver CursorLeft between the
//! final movement and MouseInput, even with a valid release inside the window.

use std::{cell::Cell, rc::Rc};
use windows::Win32::UI::WindowsAndMessaging::{MSG, WM_RBUTTONUP};
use winit::{event_loop::EventLoopBuilder, platform::windows::EventLoopBuilderExtWindows};

#[derive(Clone, Copy)]
struct Point {
    hwnd: isize,
    x: i16,
    y: i16,
}

#[derive(Default)]
pub struct ReleasePoint(Rc<Cell<Option<Point>>>);

impl ReleasePoint {
    pub fn install(&self, builder: &mut EventLoopBuilder<()>) {
        let pending = self.0.clone();
        builder.with_msg_hook(move |message| {
            // SAFETY: winit gives this callback a valid, borrowed Win32 MSG.
            // Only copy numeric fields for the current event, never the pointer.
            let message = unsafe { &*message.cast::<MSG>() };
            pending.set(Self::point(
                message.hwnd.0 as isize,
                message.message,
                message.lParam.0,
            ));
            false // Keep normal winit dispatch, including mouse capture release.
        });
    }

    fn point(hwnd: isize, kind: u32, packed: isize) -> Option<Point> {
        (kind == WM_RBUTTONUP).then_some(Point {
            hwnd,
            // GET_X_LPARAM / GET_Y_LPARAM specify signed client coordinates.
            x: packed as i16,
            y: (packed >> 16) as i16,
        })
    }

    fn take(&self, hwnd: isize) -> Option<(f32, f32)> {
        self.0
            .take()
            .filter(|p| p.hwnd == hwnd)
            .map(|p| (f32::from(p.x), f32::from(p.y)))
    }

    pub fn resolve(
        &self,
        window: &winit::window::Window,
        fallback: Option<(f32, f32)>,
    ) -> Option<(f32, f32)> {
        let size = window.inner_size();
        pet_window::win32::hwnd_of(window)
            .and_then(|hwnd| self.take(hwnd.0 as isize))
            .or(fallback)
            .filter(|&(x, y)| x >= 0. && y >= 0. && x < size.width as f32 && y < size.height as f32)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_coordinates_are_signed_consumed_once_and_bound_to_one_window() {
        let point = ReleasePoint::default();
        point
            .0
            .set(ReleasePoint::point(42, WM_RBUTTONUP, (17 << 16) | 0xfffe));
        assert_eq!(point.take(42), Some((-2., 17.)));
        assert_eq!(point.take(42), None);
        point
            .0
            .set(ReleasePoint::point(42, WM_RBUTTONUP, (-3 << 16) | 25));
        assert_eq!(point.take(42), Some((25., -3.)));
        point.0.set(ReleasePoint::point(42, WM_RBUTTONUP, 5));
        assert_eq!(point.take(55), None);
        assert_eq!(point.take(42), None);
        assert!(ReleasePoint::point(42, 0, 5).is_none());
    }
}
