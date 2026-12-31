use crate::Result;
use libloading::{
    os::windows::{self, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR, LOAD_LIBRARY_SEARCH_SYSTEM32},
    Library,
};
use std::path::{Component, Path, PathBuf, Prefix};

struct AudioDll {
    hint: &'static str,
    directory: &'static str,
    name: &'static str,
    alternate: &'static str,
}

const SNDFILE: AudioDll = AudioDll {
    hint: "BANDORI_CHAT_SNDFILE_DLL",
    directory: "_soundfile_data",
    name: if cfg!(target_arch = "aarch64") {
        "libsndfile_arm64.dll"
    } else if cfg!(target_arch = "x86") {
        "libsndfile_x86.dll"
    } else {
        "libsndfile_x64.dll"
    },
    alternate: "libsndfile-1.dll",
};
const PORTAUDIO: AudioDll = AudioDll {
    hint: "BANDORI_CHAT_PORTAUDIO_DLL",
    directory: "_sounddevice_data/portaudio-binaries",
    name: if cfg!(target_arch = "aarch64") {
        "libportaudioarm64.dll"
    } else if cfg!(target_arch = "x86") {
        "libportaudio32bit.dll"
    } else {
        "libportaudio64bit.dll"
    },
    alternate: "portaudio.dll",
};

fn valid_machine(path: &Path) -> bool {
    use std::io::{Read, Seek, SeekFrom};
    let machine: u16 = match std::env::consts::ARCH {
        "aarch64" => 0xaa64,
        "x86_64" => 0x8664,
        "x86" => 0x014c,
        _ => return false,
    };
    let Ok(mut file) = std::fs::File::open(path) else {
        return false;
    };
    let mut header = [0u8; 64];
    if file.read_exact(&mut header).is_err() || !header.starts_with(b"MZ") {
        return false;
    }
    let [a, b, c, d] = [header[60], header[61], header[62], header[63]];
    let offset = u32::from_le_bytes([a, b, c, d]);
    let mut pe = [0u8; 6];
    offset >= 64
        && file.seek(SeekFrom::Start(u64::from(offset))).is_ok()
        && file.read_exact(&mut pe).is_ok()
        && pe.starts_with(b"PE\0\0")
        && pe[4..] == machine.to_le_bytes()
}

impl AudioDll {
    fn source_wheel(&self, assets: &Path) -> Option<PathBuf> {
        if !matches!(assets.components().next(), Some(Component::Prefix(p)) if matches!(p.kind(), Prefix::Disk(_)))
            || !assets.is_absolute()
        {
            return None;
        }
        let base = assets.canonicalize().ok()?;
        for env in ["venv", ".venv"] {
            let relative = Path::new(env)
                .join("Lib/site-packages")
                .join(self.directory)
                .join(self.name);
            let file = assets.join(&relative);
            // Reject junctions or links beneath the trusted source checkout.
            if file.is_file()
                && file.canonicalize().is_ok_and(|v| v == base.join(relative))
                && valid_machine(&file)
            {
                return Some(file);
            }
        }
        None
    }

    fn candidates(&self, exe: &Path, assets: &Path, hint: Option<PathBuf>) -> Vec<PathBuf> {
        let bin = exe.parent().unwrap_or(assets);
        let wheel = Path::new(self.directory).join(self.name);
        if exe
            .file_name()
            .is_some_and(|n| n.eq_ignore_ascii_case("chat_process.exe"))
        {
            // A frozen build must never depend on a developer's Python install.
            return vec![bin.join("lib").join(wheel)];
        }
        let mut paths = Vec::new();
        if let Some(path) = hint {
            // The launcher checks the active Python installation. Also reject
            // relative paths, network shares, traversal and unrelated filenames
            // if this executable was started without the controller.
            let local_drive = matches!(path.components().next(),
                Some(Component::Prefix(p)) if matches!(p.kind(), Prefix::Disk(_)));
            if local_drive
                && path.is_absolute()
                && !path.components().any(|part| part == Component::ParentDir)
                && path.ends_with(Path::new("site-packages").join(&wheel))
            {
                paths.push(path);
            }
        }
        // Preserve standalone source builds with manually staged runtime DLLs.
        for root in [bin, assets] {
            if !root.is_absolute() {
                continue;
            }
            for dir in [root.join("lib"), root.to_owned()] {
                paths.push(dir.join(&wheel));
                paths.push(dir.join(self.name));
                paths.push(dir.join(self.alternate));
            }
        }
        paths
    }
}

/// Limit source builds to wheels from this checkout. Installed children use
/// their own bundled libraries, even if launched from an activated shell.
pub fn configure_chat_audio(cmd: &mut std::process::Command, assets: &Path, dev: bool) {
    for dll in [SNDFILE, PORTAUDIO] {
        cmd.env_remove(dll.hint);
        if dev {
            if let Some(file) = dll.source_wheel(assets) {
                cmd.env(dll.hint, file);
            }
        }
    }
}

pub(super) fn library(assets: &Path, device: bool) -> Result<(Library, PathBuf)> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let dll = if device { &PORTAUDIO } else { &SNDFILE };
    let owner = exe
        .file_name()
        .is_some_and(|n| n.eq_ignore_ascii_case("BandoriPet.exe"));
    let hint = if owner {
        // The owner has no parent launcher to validate an inherited path.
        if assets.join("settings_process.py").is_file()
            && !assets.join("settings_process.exe").is_file()
        {
            dll.source_wheel(assets)
        } else {
            None
        }
    } else {
        std::env::var_os(dll.hint).map(PathBuf::from)
    };
    let mut error = None;
    for path in dll.candidates(&exe, assets, hint) {
        if !path.is_file() {
            continue;
        }
        // SAFETY: Only load fixed names at absolute application or wheel
        // locations. Resolve dependencies beside that DLL or in System32,
        // never via the current working directory or PATH.
        let flags = LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32;
        match unsafe { windows::Library::load_with_flags(&path, flags) } {
            Ok(lib) => return Ok((lib.into(), path)),
            Err(err) => error = Some(err),
        }
    }
    match error {
        Some(err) => Err(format!("加载音频运行库 {} 失败：{err}", dll.name)),
        None => Err(format!("找不到音频运行库 {}", dll.name)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_prefers_the_launching_interpreters_wheel_and_frozen_ignores_it() {
        let root = Path::new(r"C:\Program Files\桌宠");
        for dll in [SNDFILE, PORTAUDIO] {
            let wheel = Path::new(dll.directory).join(dll.name);
            let hint = Path::new(r"D:\开发环境\Lib\site-packages").join(&wheel);
            let source = dll.candidates(&root.join("bandori-chat.exe"), root, Some(hint.clone()));
            assert_eq!(source[0], hint);
            assert!(source.iter().all(|p| p.is_absolute()));
            let bundled = dll.candidates(
                &root.join("chat_process.exe"),
                Path::new(r"D:\other"),
                Some(hint),
            );
            assert_eq!(bundled, [root.join("lib").join(wheel)]);
        }
    }

    #[test]
    fn source_rejects_invalid_dll_hints() {
        let exe = Path::new(r"C:\bin\bandori-chat.exe");
        let assets = Path::new(".");
        let expected = SNDFILE.candidates(exe, assets, None);
        let wheel = Path::new("site-packages")
            .join(SNDFILE.directory)
            .join(SNDFILE.name);
        for path in [
            wheel.clone(),
            Path::new(r"\\host\share").join(&wheel),
            Path::new(r"D:\venv\..").join(&wheel),
            Path::new(r"D:\temp").join(SNDFILE.name),
            Path::new(r"D:\Lib\site-packages\_soundfile_data").join("other.dll"),
        ] {
            assert_eq!(SNDFILE.candidates(exe, assets, Some(path)), expected);
        }
    }
}
