//! Platform adapters for the desktop owner.

mod clock;
#[cfg(windows)]
mod startup;
pub use clock::monotonic_ns;
pub use pet_window::{auto_start_enabled, set_auto_start};
#[cfg(windows)]
pub use startup::repair_auto_start;

mod displays;
pub use displays::desktop;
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
