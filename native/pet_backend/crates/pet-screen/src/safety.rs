//! OS session evidence shared by automatic and direct-editor captures.
//! Recheck on every acquisition. This is independent from application grants.
#[derive(Debug, PartialEq, Eq)]
pub enum Evidence {
    #[cfg(windows)]
    ActiveDefaultDesktop,
    #[cfg(any(not(windows), test))]
    LegacyUnverified,
}

pub fn capture_safety() -> Result<Evidence, &'static str> {
    #[cfg(windows)]
    {
        windows::safety()
    }
    #[cfg(not(windows))]
    {
        portable_safety(std::env::consts::OS)
    }
}

// Retain the historic macOS/Linux path guarded by platform capture
// permissions. These systems have no equivalent verified WTS evidence.
#[cfg(any(not(windows), test))]
fn portable_safety(os: &str) -> Result<Evidence, &'static str> {
    match os {
        "linux" | "macos" => Ok(Evidence::LegacyUnverified),
        _ => Err("safety_unsupported"),
    }
}

#[test]
fn legacy_does_not_claim_session_verification() {
    for os in ["linux", "macos"] {
        assert_eq!(portable_safety(os), Ok(Evidence::LegacyUnverified));
    }
    assert_eq!(portable_safety("unknown"), Err("safety_unsupported"));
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
        // SAFETY: a successful query provides a WTS-owned allocation of
        // size bytes. Only the current session is requested.
        unsafe {
            WTSQuerySessionInformationW(
                None,
                WTS_CURRENT_SESSION,
                WTSSessionInfoEx,
                &mut ptr,
                &mut size,
            )
            .map_err(|_| "safety_unknown")?;
            inspect_session(ptr, size as usize, win7, |buf| WTSFreeMemory(buf.0.cast()))
        }
    }

    /// SAFETY: ptr must be null or hold a WTS query result of size bytes.
    /// An owned result is released exactly once, including malformed data.
    unsafe fn inspect_session(
        ptr: PWSTR,
        size: usize,
        win7: bool,
        free: impl FnOnce(PWSTR),
    ) -> Result<(), &'static str> {
        if ptr.is_null() {
            return Err("safety_unknown");
        }
        let checked = if size >= size_of::<WTSINFOEXW>() {
            // SAFETY: a complete payload is available. Check the union level
            // before reading flags. No pointer escapes the call to free.
            let info = unsafe { ptr.0.cast::<WTSINFOEXW>().read_unaligned() };
            if info.Level == 1 {
                // SAFETY: WTS level 1 selects WTSINFOEX_LEVEL1_W.
                let data = unsafe { info.Data.WTSInfoExLevel1 };
                session_ok(data.SessionState == WTSActive, data.SessionFlags, win7)
            } else {
                Err("safety_unknown")
            }
        } else {
            Err("safety_unknown")
        };
        free(ptr);
        checked
    }

    pub(super) fn safety() -> Result<Evidence, &'static str> {
        inspect_desktop(
            check_session(),
            // SAFETY: only read access to the current input desktop is requested.
            || {
                unsafe { OpenInputDesktop(DESKTOP_CONTROL_FLAGS(0), false, DESKTOP_READOBJECTS) }
                    .ok()
            },
            // SAFETY: the owned handle stays valid until close. The writable
            // UTF-16 buffer is described by its exact byte length.
            |desktop, name| {
                unsafe {
                    GetUserObjectInformationW(
                        HANDLE(desktop.0),
                        UOI_NAME,
                        Some(name.as_mut_ptr().cast()),
                        std::mem::size_of_val(name) as u32,
                        None,
                    )
                }
                .is_ok()
            },
            // SAFETY: inspect_desktop closes every successfully opened handle once.
            |desktop| unsafe { CloseDesktop(desktop) }.is_ok(),
        )
    }

    fn inspect_desktop<H: Copy>(
        session: Result<(), &'static str>,
        open: impl FnOnce() -> Option<H>,
        read: impl FnOnce(H, &mut [u16]) -> bool,
        close: impl FnOnce(H) -> bool,
    ) -> Result<Evidence, &'static str> {
        session?;
        let desktop = open().ok_or("safety_unknown")?;
        let mut name = [0u16; 256];
        let read_ok = read(desktop, &mut name);
        if !close(desktop) || !read_ok {
            return Err("safety_unknown");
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
    fn wts_payload_and_input_desktop_are_checked_and_released_once() {
        use std::cell::Cell;
        let unknown = Err("safety_unknown");
        let denied = Err("safety_unsafe");
        for (state, flags, name, expected) in [
            (0, 1, Some("Default"), Ok(Evidence::ActiveDefaultDesktop)),
            (0, 1, Some("DEFAULT"), Ok(Evidence::ActiveDefaultDesktop)),
            (0, 0, Some("Default"), denied),
            (4, 1, Some("Default"), Err("safety_unsafe")),
            (0, -1, Some("Default"), unknown),
            (0, 1, Some("Winlogon"), Err("safety_unsafe")),
            (0, 1, None, Err("safety_unknown")),
            (0, 1, Some(""), Err("safety_unknown")),
        ] {
            // WTSINFOEXW has an eight-byte aligned union. Fill by ABI offsets
            // rather than using Rust field access to create the test payload.
            let mut payload = [0u8; 512];
            for (offset, value) in [(0, 1_i32), (8, 7), (12, state), (16, flags)] {
                payload[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
            }
            let mut freed = 0;
            let ptr = PWSTR(payload.as_mut_ptr().cast());
            // SAFETY: the byte array is initialized and remains alive for this call.
            let session = unsafe {
                inspect_session(ptr, payload.len(), false, |buf| {
                    assert_eq!(buf.0, ptr.0);
                    freed += 1;
                })
            };
            assert_eq!(freed, 1);
            let attempts = Cell::new(0);
            let closed = Cell::new(0);
            let result = inspect_desktop(
                session,
                || {
                    attempts.set(attempts.get() + 1);
                    name.map(|_| 42)
                },
                |handle, buf| {
                    assert_eq!(handle, 42);
                    for (dest, src) in buf.iter_mut().zip(name.unwrap().encode_utf16()) {
                        *dest = src;
                    }
                    true
                },
                |handle| {
                    assert_eq!(handle, 42);
                    closed.set(closed.get() + 1);
                    true
                },
            );
            assert_eq!(result, expected);
            assert_eq!(attempts.get(), usize::from(state == 0 && flags == 1));
            assert_eq!(
                closed.get(),
                usize::from(state == 0 && flags == 1 && name.is_some())
            );
        }
    }

    #[test]
    fn malformed_session_and_desktop_probe_errors_do_not_grant_access() {
        let mut payload = [0u8; 512];
        let mut freed = 0;
        for size in [4, payload.len()] {
            let ptr = PWSTR(payload.as_mut_ptr().cast());
            // SAFETY: the initialized payload is at least size bytes long.
            let result = unsafe { inspect_session(ptr, size, false, |_| freed += 1) };
            assert_eq!(result, Err("safety_unknown"));
        }
        // SAFETY: null is explicitly supported without reading or freeing.
        assert_eq!(
            unsafe { inspect_session(PWSTR::null(), 0, false, |_| freed += 1) },
            Err("safety_unknown")
        );
        assert_eq!(freed, 2);
        for read_ok in [true, false] {
            let mut closed = false;
            let result = inspect_desktop(
                Ok(()),
                || Some(()),
                |_, name| {
                    name.fill(1);
                    read_ok
                },
                |_| {
                    closed = true;
                    true
                },
            );
            assert_eq!(result, Err("safety_unknown"));
            assert!(closed);
        }
        assert_eq!(
            inspect_desktop::<()>(
                Err("safety_unknown"),
                || panic!("opened"),
                |_, _| panic!("read"),
                |_| panic!("closed")
            ),
            Err("safety_unknown")
        );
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
