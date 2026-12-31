//! Windows login entry. Queries only open an existing key. Registry handles
//! and buffers are local to a single synchronous operation.

use std::{io, path::Path};
use windows::{
    core::{w, PCWSTR},
    Win32::{
        Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS, WIN32_ERROR},
        System::Registry::{
            RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW,
            RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE,
            REG_OPEN_CREATE_OPTIONS, REG_SAM_FLAGS, REG_SZ, REG_VALUE_TYPE,
        },
    },
};

const NAME: PCWSTR = w!("BandoriPet");
const RUN: PCWSTR = w!(r"Software\Microsoft\Windows\CurrentVersion\Run");

struct Key(HKEY);
impl Drop for Key {
    fn drop(&mut self) {
        // SAFETY: Key owns exactly one handle returned by an open/create call.
        let _ = unsafe { RegCloseKey(self.0) };
    }
}

fn check(status: WIN32_ERROR) -> io::Result<()> {
    if status == ERROR_SUCCESS {
        Ok(())
    } else {
        Err(io::Error::from_raw_os_error(status.0 as i32))
    }
}

impl Key {
    fn open(access: REG_SAM_FLAGS, create: bool) -> io::Result<Option<Key>> {
        let mut key = HKEY::default();
        // SAFETY: RUN is a static, NUL-terminated string and key points to
        // writable storage. Creating a Run key requires an explicit opt-in.
        let result = unsafe {
            if create {
                RegCreateKeyExW(
                    HKEY_CURRENT_USER,
                    RUN,
                    None,
                    PCWSTR::null(),
                    REG_OPEN_CREATE_OPTIONS(0),
                    access,
                    None,
                    &mut key,
                    None,
                )
            } else {
                RegOpenKeyExW(HKEY_CURRENT_USER, RUN, None, access, &mut key)
            }
        };
        if !create && result == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        check(result)?;
        Ok(Some(Key(key)))
    }

    fn read(&self) -> io::Result<Option<String>> {
        let mut data = vec![0u16; 32768];
        let mut size = (data.len() * 2) as u32;
        let mut kind = REG_VALUE_TYPE::default();
        // SAFETY: data is mutable and can store size bytes. The key handle
        // remains live until the query completes. Both output fields are valid.
        let result = unsafe {
            RegQueryValueExW(
                self.0,
                NAME,
                None,
                Some(&mut kind),
                Some(data.as_mut_ptr().cast()),
                Some(&mut size),
            )
        };
        if result == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        check(result)?;
        decode(&data, size, kind).map(Some)
    }

    fn write(&self, exe: &Path) -> io::Result<()> {
        let text = command(exe)?;
        let bytes: Vec<u8> = text
            .encode_utf16()
            .chain([0])
            .flat_map(u16::to_le_bytes)
            .collect();
        // SAFETY: This REG_SZ is NUL-terminated UTF-16LE and the backing slice
        // lives until the synchronous write completes.
        check(unsafe { RegSetValueExW(self.0, NAME, None, REG_SZ, Some(&bytes)) })
    }

    fn remove(&self) -> io::Result<()> {
        // SAFETY: NAME is static and this is a live handle with KEY_SET_VALUE.
        let result = unsafe { RegDeleteValueW(self.0, NAME) };
        if result == ERROR_FILE_NOT_FOUND {
            Ok(())
        } else {
            check(result)
        }
    }
}

fn decode(data: &[u16], bytes: u32, kind: REG_VALUE_TYPE) -> io::Result<String> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "unrecognized login entry");
    if kind != REG_SZ || !bytes.is_multiple_of(2) {
        return Err(invalid());
    }
    let data = data.get(..bytes as usize / 2).ok_or_else(invalid)?;
    let value = data.strip_suffix(&[0]).unwrap_or(data);
    if value.contains(&0) {
        return Err(invalid());
    }
    String::from_utf16(value).map_err(|_| invalid())
}

fn command(exe: &Path) -> io::Result<String> {
    let Some(path) = exe
        .to_str()
        .filter(|path| exe.is_absolute() && !path.contains(['"', '\0']))
    else {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid login executable",
        ));
    };
    Ok(format!("\"{path}\""))
}

fn matches_exe(value: &str, exe: &Path) -> bool {
    let value = value.trim();
    let path = value
        .strip_prefix('"')
        .and_then(|v| v.strip_suffix('"'))
        .unwrap_or(value);
    exe.to_str()
        .is_some_and(|current| path.eq_ignore_ascii_case(current))
}

pub(super) fn read_run_value(exe: &Path) -> bool {
    Key::open(KEY_QUERY_VALUE, false)
        .ok()
        .flatten()
        .and_then(|key| key.read().ok().flatten())
        .is_some_and(|value| matches_exe(&value, exe))
}

pub(super) fn write_run_value(exe: &Path, enabled: bool) -> io::Result<()> {
    let Some(key) = Key::open(KEY_SET_VALUE | KEY_QUERY_VALUE, enabled)? else {
        return Ok(());
    };
    match key.read()? {
        Some(value) if !matches_exe(&value, exe) => Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "a custom login entry already exists",
        )),
        Some(_) if !enabled => key.remove(),
        None if enabled => key.write(exe),
        _ => Ok(()),
    }
}

pub(super) fn replace_existing(
    exe: &Path,
    eligible: impl FnOnce(&str) -> bool,
) -> io::Result<bool> {
    let Some(key) = Key::open(KEY_QUERY_VALUE, false)? else {
        return Ok(false);
    };
    let old = key.read()?;
    drop(key);
    update_existing(old, eligible, |expected| {
        let Some(key) = Key::open(KEY_QUERY_VALUE | KEY_SET_VALUE, false)? else {
            return Ok(false);
        };
        // The eligibility check may have required filesystem I/O. Re-read
        // under the write handle before touching the value.
        if key.read()?.as_deref() != Some(expected) {
            return Ok(false);
        }
        key.write(exe)?;
        Ok(true)
    })
}

fn update_existing(
    old: Option<String>,
    eligible: impl FnOnce(&str) -> bool,
    replace: impl FnOnce(&str) -> io::Result<bool>,
) -> io::Result<bool> {
    let Some(value) = old.filter(|s| !s.trim().is_empty() && eligible(s)) else {
        return Ok(false);
    };
    replace(&value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registry_value_requires_plain_utf16_without_embedded_nuls() {
        let value: Vec<u16> = "中文 路径".encode_utf16().chain([0]).collect();
        assert_eq!(
            decode(&value, (value.len() * 2) as u32, REG_SZ).unwrap(),
            "中文 路径"
        );
        assert!(decode(&[65, 0, 66, 0], 8, REG_SZ).is_err());
        assert!(decode(&[65, 0], 3, REG_SZ).is_err());
        assert!(decode(&[65, 0], 4, REG_VALUE_TYPE::default()).is_err());
        assert!(decode(&[0xd800, 0], 4, REG_SZ).is_err());
    }

    #[test]
    fn no_real_registry_is_needed_to_test_commands_and_repair() {
        let exe = Path::new(r"C:\应用 路径\BandoriPet.exe");
        let cmd = command(exe).unwrap();
        assert_eq!(cmd, r#""C:\应用 路径\BandoriPet.exe""#);
        assert!(matches_exe(&cmd, exe));
        assert!(!matches_exe(&format!("{cmd} --debug"), exe));
        for old in [None, Some(String::new()), Some("custom".to_owned())] {
            assert!(!update_existing(old, |_| false, |_| panic!("must preserve")).unwrap());
        }
        let old = Some("stale".to_owned());
        assert!(!update_existing(old.clone(), |_| true, |_| Ok(false)).unwrap());
        assert!(update_existing(
            old.clone(),
            |_| true,
            |value| {
                assert_eq!(value, "stale");
                Ok(true)
            }
        )
        .unwrap());
        assert!(update_existing(
            old,
            |_| true,
            |_| Err(io::ErrorKind::PermissionDenied.into())
        )
        .is_err());
    }
}
