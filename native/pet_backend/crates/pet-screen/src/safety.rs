//! OS session evidence shared by automatic and direct-editor captures.
//! Recheck on every acquisition. This is independent from application grants.
#[derive(PartialEq, Eq)]
pub enum Evidence {
    #[cfg(windows)]
    ActiveDefaultDesktop,
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    LegacyUnverified,
}

pub fn capture_safety() -> Result<Evidence, &'static str> {
    #[cfg(windows)]
    {
        windows::safety()
    }
    // Retain the historic macOS/Linux path guarded by platform capture
    // permissions. These systems have no equivalent verified WTS evidence.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    {
        Ok(Evidence::LegacyUnverified)
    }
    #[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
    {
        Err("safety_unsupported")
    }
}

#[cfg(windows)]
mod windows {
    use super::Evidence;
    use std::{mem::size_of, sync::OnceLock};
    use windows::{
        core::PWSTR,
        Win32::{
            Foundation::HANDLE,
            System::{
                RemoteDesktop::{
                    WTSActive, WTSFreeMemory, WTSQuerySessionInformationW, WTSSessionInfoEx,
                    WTSINFOEXW, WTS_CURRENT_SESSION,
                },
                StationsAndDesktops::{
                    CloseDesktop, GetUserObjectInformationW, OpenInputDesktop,
                    DESKTOP_CONTROL_FLAGS, DESKTOP_READOBJECTS, UOI_NAME,
                },
                SystemInformation::{GetVersionExW, OSVERSIONINFOW},
            },
        },
    };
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

    #[test]
    fn unknown_or_inactive_sessions_never_authorize_capture() {
        assert!(session_ok(true, 1, false).is_ok());
        assert!(session_ok(true, 0, true).is_ok());
        assert_eq!(session_ok(false, 1, false), Err("safety_unsafe"));
        assert_eq!(session_ok(true, 0, false), Err("safety_unsafe"));
        assert_eq!(session_ok(true, -1, false), Err("safety_unknown"));
    }
}
