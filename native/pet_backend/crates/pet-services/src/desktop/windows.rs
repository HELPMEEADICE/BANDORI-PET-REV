use super::Evidence;
use std::{mem::size_of, path::Path, sync::OnceLock};
use windows::{
    core::PWSTR,
    Win32::{
        Foundation::{CloseHandle, HANDLE},
        System::{
            RemoteDesktop::{
                WTSActive, WTSFreeMemory, WTSQuerySessionInformationW, WTSSessionInfoEx,
                WTSINFOEXW, WTS_CURRENT_SESSION,
            },
            StationsAndDesktops::{
                CloseDesktop, GetUserObjectInformationW, OpenInputDesktop, DESKTOP_CONTROL_FLAGS,
                DESKTOP_READOBJECTS, UOI_NAME,
            },
            SystemInformation::{GetTickCount64, GetVersionExW, OSVERSIONINFOW},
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

fn session_ok(active: bool, flags: i32, win7: bool) -> Result<(), &'static str> {
    if !matches!(flags, 0 | 1) {
        return Err("safety_unknown");
    }
    if !active || flags != i32::from(!win7) {
        return Err("safety_unsafe");
    }
    Ok(())
}

fn check_session() -> Result<(), &'static str> {
    static WINDOWS_7: OnceLock<Option<bool>> = OnceLock::new();
    let win7 = WINDOWS_7
        .get_or_init(|| {
            let mut version = OSVERSIONINFOW {
                dwOSVersionInfoSize: size_of::<OSVERSIONINFOW>() as u32,
                ..Default::default()
            };
            // SAFETY: the output struct records its exact size. Win7 inverted the
            // documented lock/unlock flags. Unknown versions cannot grant access.
            unsafe { GetVersionExW(&mut version) }
                .ok()
                .map(|_| (version.dwMajorVersion, version.dwMinorVersion) == (6, 1))
        })
        .ok_or("safety_unknown")?;
    let mut ptr = PWSTR::null();
    let mut size = 0;
    // SAFETY: the WTS-owned allocation is validated for size and the union's
    // active level before access. No data or pointer escapes WTSFreeMemory.
    unsafe {
        WTSQuerySessionInformationW(
            None,
            WTS_CURRENT_SESSION,
            WTSSessionInfoEx,
            &mut ptr,
            &mut size,
        )
        .map_err(|_| "safety_unknown")?;
        if ptr.is_null() {
            return Err("safety_unknown");
        }
        let checked = if (size as usize) >= size_of::<WTSINFOEXW>() {
            let info = ptr.0.cast::<WTSINFOEXW>().read_unaligned();
            if info.Level == 1 {
                let data = info.Data.WTSInfoExLevel1;
                session_ok(data.SessionState == WTSActive, data.SessionFlags, win7)
            } else {
                Err("safety_unknown")
            }
        } else {
            Err("safety_unknown")
        };
        WTSFreeMemory(ptr.0.cast());
        checked
    }
}

pub(super) fn safety() -> Result<Evidence, &'static str> {
    check_session()?;
    let mut name = [0u16; 256];
    // SAFETY: the input-desktop handle is owned by this scope and closed even
    // if querying the UTF-16 name fails. The byte count matches the buffer.
    unsafe {
        let desktop = OpenInputDesktop(DESKTOP_CONTROL_FLAGS(0), false, DESKTOP_READOBJECTS)
            .map_err(|_| "safety_unknown")?;
        let result = GetUserObjectInformationW(
            HANDLE(desktop.0),
            UOI_NAME,
            Some(name.as_mut_ptr().cast()),
            std::mem::size_of_val(&name) as u32,
            None,
        );
        let _ = CloseDesktop(desktop);
        result.map_err(|_| "safety_unknown")?;
    }
    let size = name
        .iter()
        .position(|n| *n == 0)
        .filter(|n| *n != 0)
        .ok_or("safety_unknown")?;
    if String::from_utf16_lossy(&name[..size]).eq_ignore_ascii_case("default") {
        Ok(Evidence::ActiveDefaultDesktop)
    } else {
        Err("safety_unsafe")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn idle_wrap_and_lock_evidence() {
        assert_eq!(elapsed((1u64 << 32) + 750, u32::MAX - 249), 1);
        assert_eq!(elapsed((1u64 << 32) + 3000, 1000), 2);
        assert_eq!(elapsed((1u64 << 32) + 800, u32::MAX - 1200), 2);
        assert!(session_ok(true, 1, false).is_ok());
        assert!(session_ok(true, 0, true).is_ok());
        assert_eq!(session_ok(false, 1, false), Err("safety_unsafe"));
        assert_eq!(session_ok(true, 0, false), Err("safety_unsafe"));
        assert_eq!(session_ok(true, -1, false), Err("safety_unknown"));
    }
}
