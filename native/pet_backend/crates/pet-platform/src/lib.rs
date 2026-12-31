//! Platform adapters for the desktop owner.
use serde_json::{json, Value};

mod clock;
#[cfg(windows)]
mod startup;
pub use clock::monotonic_ns;
pub use pet_window::{auto_start_enabled, set_auto_start};
#[cfg(windows)]
pub use startup::repair_auto_start;

#[cfg(windows)]
fn scale(rect: [i32; 4]) -> f64 {
    use windows_sys::Win32::{
        Foundation::POINT,
        Graphics::Gdi::{MonitorFromPoint, MONITOR_DEFAULTTONEAREST},
        UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI},
    };
    let (mut x, mut y) = (96, 96);
    // SAFETY: MonitorFromPoint returns a borrowed handle, and the two
    // output pointers remain valid for the duration of the DPI query.
    unsafe {
        let monitor = MonitorFromPoint(
            POINT {
                x: rect[0],
                y: rect[1],
            },
            MONITOR_DEFAULTTONEAREST,
        );
        if GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &mut x, &mut y) == 0 && x > 0 {
            return x as f64 / 96.0;
        }
    }
    1.0
}
#[cfg(not(windows))]
fn scale(_rect: [i32; 4]) -> f64 {
    1.0
}

pub fn desktop() -> Value {
    let mut screens = pet_window::placement::monitors();
    screens.sort_by_key(|m| !m.is_primary);
    let screens=screens.into_iter().map(|m|{
        let scale=scale(m.geometry);
        let logical=|r:[i32;4]|{
            let mut rect=r;
            for i in 0..4{
                let origin=if i<2{m.geometry[i]}else{0};
                rect[i]=origin+((r[i]-origin)as f64/scale).round() as i32;
            }
            rect
        };
        json!({"name":m.name,"geometry":logical(m.geometry),"available":logical(m.work),"bounds":logical(m.work),"scale":scale})
    }).collect::<Vec<_>>();
    #[cfg(windows)]
    let cursor = pet_window::cursor_position();
    #[cfg(target_os = "linux")]
    let cursor = pet_window::x11::cursor_position();
    #[cfg(not(any(windows, target_os = "linux")))]
    let cursor: Option<(f32, f32)> = None;
    let mut snapshot = json!({"screens":screens});
    if let Some((x, y)) = cursor {
        snapshot["cursor"] = json!([x as i32, y as i32]);
    }
    snapshot
}
#[cfg(any(target_os = "linux", target_os = "macos"))]
mod shortcuts;
pub mod tray;

pub fn initialize() {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::HiDpi::{
            SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        };
        // SAFETY: called once before any windows or UI threads are created.
        unsafe {
            SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
    }
}
