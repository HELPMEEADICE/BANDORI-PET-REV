//! Stable queue names shared with mapped_memory.py and shared_memory_ipc.py.
//! The digests are filename encodings only. Access control comes from the
//! private per-user directory and per-session random identifier.
use sha1::{Digest, Sha1};
use sha2::Sha256;
use std::{
    env, fs, io,
    path::{Path, PathBuf},
};

pub fn session_name(root: &Path) -> String {
    env::var("BANDORI_PET_IPC_SERVER_NAME")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            let path = locator(root).ok()?;
            if fs::symlink_metadata(&path).ok()?.len() > 256 {
                return None;
            }
            fs::read_to_string(path)
                .ok()
                .filter(|s| !s.is_empty() && !s.contains(['\r', '\n']))
        })
        .unwrap_or_else(|| {
            format!(
                "BandoriPet-{:.12}",
                format!("{:x}", Sha1::digest(root.to_string_lossy().as_bytes()))
            )
        })
}

fn locator(root: &Path) -> io::Result<PathBuf> {
    let root = root.canonicalize()?;
    Ok(directory()?.join(format!(
        "{:x}.session",
        Sha256::digest(root.to_string_lossy().as_bytes())
    )))
}

/// Only the holder of the application's exclusive data-directory lock may
/// publish or retire this discovery record. Never place it among shared assets.
pub struct SessionRecord(PathBuf);

impl SessionRecord {
    pub fn publish(root: &Path, session: &str) -> io::Result<Self> {
        use io::Write;
        let path = locator(root)?;
        if session.len() > 256 || session.is_empty() || session.contains(['\r', '\n']) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid session",
            ));
        }
        match fs::remove_file(&path) {
            Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
            _ => {}
        }
        let mut opts = fs::OpenOptions::new();
        opts.create_new(true).write(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut file = opts.open(&path)?;
        let record = Self(path);
        file.write_all(session.as_bytes())?;
        Ok(record)
    }
}

impl Drop for SessionRecord {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn key(session: &str, lane: &str) -> String {
    let digest = Sha1::digest(format!("{session}::{lane}"));
    let label: String = format!("{session}-{lane}")
        .chars()
        .take(48)
        .map(|c| {
            if c.is_alphanumeric() || "._-".contains(c) {
                c
            } else {
                '-'
            }
        })
        .collect();
    format!("BandoriPet-{label}-{:.16}", format!("{digest:x}"))
}

fn directory() -> io::Result<PathBuf> {
    #[cfg(unix)]
    // SAFETY: getuid takes no arguments and has no preconditions.
    let user = unsafe { libc::getuid() }.to_string();
    #[cfg(not(unix))]
    let user = env::var("USERNAME").unwrap_or_else(|_| "user".into());
    let dir = env::temp_dir().join(format!(
        "bandori-ipc-{:.16}",
        format!("{:x}", Sha256::digest(&user))
    ));
    let builder = fs::DirBuilder::new();
    #[cfg(unix)]
    let builder = {
        use std::os::unix::fs::DirBuilderExt;
        let mut builder = builder;
        builder.mode(0o700);
        builder
    };
    match builder.create(&dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    let meta = fs::symlink_metadata(&dir)?;
    if !meta.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "invalid IPC directory",
        ));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if meta.uid().to_string() != user || meta.mode() & 0o077 != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "unsafe IPC permissions",
            ));
        }
    }
    Ok(dir)
}

pub fn main_queue_paths(session: &str) -> io::Result<[PathBuf; 4]> {
    let dir = directory()?;
    Ok(["main-in", "main-reliable-in", "main-out", "main-control"]
        .map(|lane| dir.join(format!("{:x}.shm", Sha256::digest(key(session, lane))))))
}

#[test]
fn matches_python_unicode_session() {
    assert_eq!(
        key("测试 session", "main-in"),
        "BandoriPet-测试-session-main-in-ec16ab5e6dddf79f"
    );
}
