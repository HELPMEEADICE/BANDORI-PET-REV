//! A top-down DIB feeds a no-activate layered window. Alpha zero pixels fall
//! through Windows hit testing; no opaque HWND swapchain or GPU setup is needed.
use crate::{
    host::{Host, Input, View},
    ipc,
};
use std::{
    collections::HashMap,
    io,
    mem::size_of,
    ptr::{null, null_mut},
    time::{Duration, Instant},
};
use windows_sys::{
    core::w,
    Win32::{
        Foundation::{HWND, LPARAM, LRESULT, POINT, SIZE, WAIT_FAILED, WPARAM},
        Graphics::Gdi::*,
        Media::{timeBeginPeriod, timeEndPeriod},
        System::{
            LibraryLoader::GetModuleHandleW,
            Threading::{GetCurrentThreadId, INFINITE},
        },
        UI::{HiDpi::*, Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
    },
};
#[path = "outside.rs"]
mod outside;
use outside::OutsideGate;

const CLASS: *const u16 = w!("BandoriPet.Radial");
const WAKE: u32 = WM_APP + 1;
const MOUSE_LEAVE: u32 = 0x02a3;

unsafe extern "system" fn wndproc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match msg {
        WM_MOUSEACTIVATE => MA_NOACTIVATE as isize,
        WM_ERASEBKGND | WM_SETCURSOR => 1,
        WM_CLOSE => {
            PostMessageW(hwnd, WM_APP, 0, 0);
            0
        }
        _ => DefWindowProcW(hwnd, msg, w, l),
    }
}
struct Dib {
    dc: HDC,
    bitmap: HBITMAP,
    old: HGDIOBJ,
    bits: *mut u8,
    side: u32,
}
impl Dib {
    fn new(side: u32) -> io::Result<Self> {
        let info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: side as i32,
                biHeight: -(side as i32),
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                ..Default::default()
            },
            ..Default::default()
        };
        // SAFETY: this DC and its selected 32-bit surface belong to this UI thread.
        unsafe {
            let dc = CreateCompatibleDC(null_mut());
            if dc.is_null() {
                return Err(io::Error::last_os_error());
            }
            let mut bits = null_mut();
            let bitmap = CreateDIBSection(dc, &info, DIB_RGB_COLORS, &mut bits, null_mut(), 0);
            if bitmap.is_null() {
                let err = io::Error::last_os_error();
                DeleteDC(dc);
                return Err(err);
            }
            let old = SelectObject(dc, bitmap);
            Ok(Self {
                dc,
                bitmap,
                old,
                bits: bits.cast(),
                side,
            })
        }
    }
}
impl Drop for Dib {
    fn drop(&mut self) {
        // SAFETY: deselect before destroying the bitmap, then dispose of the memory DC.
        unsafe {
            SelectObject(self.dc, self.old);
            DeleteObject(self.bitmap);
            DeleteDC(self.dc);
        }
    }
}
struct Popup {
    hwnd: HWND,
    dib: Dib,
    revision: u64,
    gate: OutsideGate,
    visible: bool,
}
impl Drop for Popup {
    fn drop(&mut self) {
        unsafe {
            DestroyWindow(self.hwnd);
        }
    }
}
fn pressed() -> bool {
    [VK_LBUTTON, VK_RBUTTON, VK_MBUTTON]
        .into_iter()
        .any(|k| unsafe { GetAsyncKeyState(k as i32) < 0 })
}
impl Popup {
    fn new(view: &View) -> io::Result<Self> {
        let dib = Dib::new(view.placement.size)?;
        // Created hidden. The first UpdateLayeredWindow supplies position, size and
        // fully initialized pixels in the very same operation.
        let hwnd = unsafe {
            CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
                CLASS,
                w!("BandoriPet-RadialMenu"),
                WS_POPUP,
                0,
                0,
                0,
                0,
                null_mut(),
                null_mut(),
                GetModuleHandleW(null()),
                null(),
            )
        };
        if hwnd.is_null() {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            hwnd,
            dib,
            revision: 0,
            gate: OutsideGate::default(),
            visible: false,
        })
    }
    fn present(&mut self, v: &View) -> io::Result<()> {
        if self.revision == v.revision {
            return Ok(());
        }
        let placement = &v.placement;
        if self.dib.side != placement.size {
            self.dib = Dib::new(placement.size)?;
        }
        let side = self.dib.side as i32;
        let size = SIZE { cx: side, cy: side };
        let [ox, oy, ..] = placement.screen.geometry;
        let scale = placement.screen.scale;
        let dest = POINT {
            x: physical(ox, placement.x, scale),
            y: physical(oy, placement.y, scale),
        };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        // SAFETY: the DIB is top-down, with exactly side*side four-byte pixels;
        // no Win32 drawing is pending. ULW copies its source before returning.
        unsafe {
            let dst = std::slice::from_raw_parts_mut(self.dib.bits, (side * side * 4) as usize);
            for (src, dst) in v
                .pixels
                .as_chunks::<4>()
                .0
                .iter()
                .zip(dst.as_chunks_mut::<4>().0)
            {
                dst.copy_from_slice(&[src[2], src[1], src[0], src[3]]);
            }
            if UpdateLayeredWindow(
                self.hwnd,
                null_mut(),
                &dest,
                &size,
                self.dib.dc,
                &POINT::default(),
                0,
                &blend,
                ULW_ALPHA,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }
            if !self.gate.current(v.request_id) || !self.visible {
                self.gate.show(v.request_id, pressed());
                SetWindowPos(
                    self.hwnd,
                    HWND_TOPMOST,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                );
                self.visible = true;
            }
        }
        self.revision = v.revision;
        Ok(())
    }
    fn message(&self, host: &mut Host, id: &str, msg: &MSG) {
        let Some(v) = host.views.get(id) else { return };
        if !self.gate.current(v.request_id) {
            return;
        }
        let scale = v.placement.screen.scale;
        let x = (msg.lParam as i16) as f64 / scale;
        let y = ((msg.lParam >> 16) as i16) as f64 / scale;
        // SAFETY: all handles are live for the duration of dispatch on their owner thread.
        unsafe {
            match msg.message {
                WM_MOUSEMOVE => {
                    let mut track = TRACKMOUSEEVENT {
                        cbSize: size_of::<TRACKMOUSEEVENT>() as u32,
                        dwFlags: TME_LEAVE,
                        hwndTrack: self.hwnd,
                        dwHoverTime: 0,
                    };
                    TrackMouseEvent(&mut track);
                    host.input(id, Input::Move(x, y));
                    let cursor = match host.views[id].cursor() {
                        "pointer" => IDC_HAND,
                        "forbidden" => IDC_NO,
                        _ => IDC_ARROW,
                    };
                    SetCursor(LoadCursorW(null_mut(), cursor));
                }
                MOUSE_LEAVE => host.input(id, Input::Leave),
                WM_LBUTTONDOWN => {
                    SetCapture(self.hwnd);
                    host.input(id, Input::Move(x, y));
                    host.input(id, Input::Down);
                }
                WM_LBUTTONUP => {
                    ReleaseCapture();
                    host.input(id, Input::Up);
                }
                WM_APP => host.input(id, Input::Escape),
                WM_KEYDOWN if msg.wParam == VK_ESCAPE as usize => host.input(id, Input::Escape),
                _ => {}
            }
        }
    }
}
fn physical(origin: i32, logical: i32, scale: f64) -> i32 {
    let offset = (f64::from(logical) - f64::from(origin)) * scale;
    (f64::from(origin) + offset.round()) as i32
}

pub fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut host = Host::default();
    let mut windows: HashMap<String, Popup> = HashMap::new();
    let mut msg = MSG::default();
    // SAFETY: set per-monitor DPI awareness before creating any HWND. Prime this
    // thread's Win32 message queue before the reader can issue its first wake.
    let tid = unsafe {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let class = WNDCLASSW {
            hInstance: GetModuleHandleW(null()),
            lpszClassName: CLASS,
            lpfnWndProc: Some(wndproc),
            ..Default::default()
        };
        if RegisterClassW(&class) == 0 {
            return Err(io::Error::last_os_error().into());
        }
        PeekMessageW(&mut msg, null_mut(), 0, 0, PM_NOREMOVE);
        GetCurrentThreadId()
    };
    let commands = ipc::start(move || unsafe {
        PostThreadMessageW(tid, WAKE, 0, 0);
    })?;
    let mut check = Instant::now();
    let mut high_resolution = false;
    loop {
        while unsafe { PeekMessageW(&mut msg, null_mut(), 0, 0, PM_REMOVE) } != 0 {
            if msg.message == WM_QUIT {
                return Ok(());
            }
            if let Some((id, popup)) = windows
                .iter()
                .find(|(_, p)| p.hwnd == msg.hwnd && p.visible)
            {
                popup.message(&mut host, id, &msg);
            }
            unsafe {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
        ipc::check()?;
        for line in commands.try_iter().take(ipc::COMMANDS) {
            if !host.command(&line) {
                return Ok(());
            }
        }
        let now = Instant::now();
        if !host.views.is_empty() && now >= check {
            check = now + Duration::from_millis(25);
            let down = pressed();
            let escape = unsafe { GetAsyncKeyState(VK_ESCAPE as i32) < 0 };
            for (id, popup) in &mut windows {
                let Some(view) = host.views.get(id) else {
                    continue;
                };
                if !popup.visible || !popup.gate.current(view.request_id) {
                    continue;
                }
                if escape {
                    host.input(id, Input::Escape);
                } else if popup.gate.sample(view.request_id, down) {
                    let mut point = POINT::default();
                    unsafe {
                        GetCursorPos(&mut point);
                        ScreenToClient(popup.hwnd, &mut point);
                    }
                    let scale = view.placement.screen.scale;
                    if !view.interactive(point.x as f64 / scale, point.y as f64 / scale) {
                        host.input(id, Input::Outside);
                    }
                }
            }
        }
        let delay = host.tick();
        if high_resolution != delay.is_some() {
            high_resolution = delay.is_some();
            unsafe {
                if high_resolution {
                    timeBeginPeriod(1);
                } else {
                    timeEndPeriod(1);
                }
            }
        }
        windows.retain(|id, p| {
            if p.visible && !host.views.contains_key(id) {
                unsafe {
                    ShowWindow(p.hwnd, SW_HIDE);
                }
                p.visible = false;
            }
            host.retained(id)
        });
        for (id, v) in &host.views {
            if !windows.contains_key(id) {
                windows.insert(id.clone(), Popup::new(v)?);
            }
            windows.get_mut(id).unwrap().present(v)?;
        }
        let timeout = if host.views.is_empty() {
            INFINITE
        } else {
            let until = delay.map_or(check, |d| (now + d).min(check));
            (until
                .saturating_duration_since(Instant::now())
                .as_secs_f64()
                * 1000.)
                .ceil() as u32
        };
        if unsafe {
            MsgWaitForMultipleObjectsEx(0, null(), timeout, QS_ALLINPUT, MWMO_INPUTAVAILABLE)
        } == WAIT_FAILED
        {
            return Err(io::Error::last_os_error().into());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::physical;

    #[test]
    fn scales_offsets_relative_to_negative_monitor_origins_and_clamps_overflow() {
        assert_eq!(physical(-2560, -2160, 1.25), -2060);
        assert_eq!(physical(3840, 4240, 1.5), 4440);
        assert_eq!(physical(i32::MAX, i32::MIN, 2.), i32::MIN);
        assert_eq!(physical(i32::MIN, i32::MAX, 2.), i32::MAX);
    }
}
