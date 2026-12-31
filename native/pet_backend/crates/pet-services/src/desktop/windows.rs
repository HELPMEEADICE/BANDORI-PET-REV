use std::{mem::size_of, path::Path};
use windows::{
    core::PWSTR,
    Win32::{
        Foundation::CloseHandle,
        System::{
            SystemInformation::GetTickCount64,
            Threading::{
                OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_FORMAT,
                PROCESS_QUERY_LIMITED_INFORMATION,
            },
        },
        UI::{
            Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO},
            WindowsAndMessaging::{GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId},
        },
    },
};

fn elapsed(now: u64, last: u32) -> u32 {
    (now as u32).wrapping_sub(last) / 1000
}

pub(super) fn foreground() -> (String, String, String, u32) {
    let mut input = LASTINPUTINFO {
        cbSize: size_of::<LASTINPUTINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: all output buffers live across their synchronous Win32 calls.
    // The HWND is borrowed. Every successful OpenProcess returns one handle
    // closed immediately after the only image-name query, including on error.
    unsafe {
        let idle = if GetLastInputInfo(&mut input).as_bool() {
            elapsed(GetTickCount64(), input.dwTime)
        } else {
            0
        };
        let hwnd = GetForegroundWindow();
        let mut pid = 0;
        let mut title = String::new();
        if !hwnd.0.is_null() {
            let mut buffer = [0u16; 1024];
            let used = GetWindowTextW(hwnd, &mut buffer).max(0) as usize;
            let flat = String::from_utf16_lossy(&buffer[..used])
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            title = if flat.chars().count() > 140 {
                flat.chars().take(139).collect::<String>() + "..."
            } else {
                flat
            };
            GetWindowThreadProcessId(hwnd, Some(&mut pid));
        }
        let mut process = String::new();
        let mut app = String::new();
        if pid != 0 {
            if let Ok(handle) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) {
                let mut buffer = vec![0u16; 32768];
                let mut size = buffer.len() as u32;
                let result = QueryFullProcessImageNameW(
                    handle,
                    PROCESS_NAME_FORMAT(0),
                    PWSTR(buffer.as_mut_ptr()),
                    &mut size,
                );
                let _ = CloseHandle(handle);
                if result.is_ok() {
                    let path = String::from_utf16_lossy(&buffer[..size as usize]);
                    let file = Path::new(&path);
                    process = file
                        .file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .to_lowercase();
                    app = file
                        .file_stem()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .into_owned();
                }
            }
        }
        (process, app, title, idle)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn elapsed_time_handles_tick_wrap() {
        assert_eq!(elapsed((1u64 << 32) + 750, u32::MAX - 249), 1);
        assert_eq!(elapsed((1u64 << 32) + 3000, 1000), 2);
        assert_eq!(elapsed((1u64 << 32) + 800, u32::MAX - 1200), 2);
    }
}
