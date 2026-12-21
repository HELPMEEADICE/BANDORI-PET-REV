//! DX12 HWND swap chains are opaque. Exclude the unpainted corners from
//! the native window so the desktop remains visible through them.
use super::{ChatWindow, ComponentHandle, WinitWindowAccessor};
use chat_ui::slint::winit_030::winit::raw_window_handle::{HasWindowHandle, RawWindowHandle};
use windows::Win32::{
    Foundation::HWND,
    Graphics::Gdi::{CreateRoundRectRgn, DeleteObject, SetWindowRgn},
};

pub(super) fn handle(ui: &ChatWindow) -> Option<HWND> {
    ui.window()
        .with_winit_window(|raw| match raw.window_handle().ok()?.as_raw() {
            RawWindowHandle::Win32(win) => Some(HWND(win.hwnd.get() as _)),
            _ => None,
        })
        .flatten()
}

#[derive(Default)]
pub(super) struct WindowRegion {
    applied: Option<(HWND, i32, i32, i32)>,
}

impl WindowRegion {
    pub(super) fn sync(&mut self, ui: &ChatWindow) {
        let window = ui.window();
        let size = window.size();
        let (w, h) = (size.width as i32, size.height as i32);
        if w <= 0 || h <= 0 {
            return;
        }
        let diameter = (2. * ui.get_roundness() * window.scale_factor()).round() as i32;
        let Some(hwnd) = handle(ui) else { return };
        let key = (hwnd, w, h, diameter);
        // SetWindowRgn itself requests a repaint.
        if self.applied == Some(key) {
            return;
        }
        // SAFETY: the HWND is live on the UI thread. Windows owns the
        // region on success only. A framed window uses its default shape.
        unsafe {
            let region = if diameter > 0 {
                let r = CreateRoundRectRgn(0, 0, w + 1, h + 1, diameter, diameter);
                if r.is_invalid() {
                    return;
                }
                Some(r)
            } else {
                None
            };
            if SetWindowRgn(hwnd, region, true) != 0 {
                self.applied = Some(key);
            } else if let Some(r) = region {
                let _ = DeleteObject(r.into());
            }
        }
    }
}
