use crate::{invalid, Result};
use caseless::Caseless;
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    fs::{self, File},
    io::{self, Read},
    path::{Path, PathBuf},
};
use unicode_normalization::UnicodeNormalization;
use walkdir::WalkDir;

pub(crate) const FILE_LIMIT: u64 = 256 << 20;
pub(crate) const TOTAL_LIMIT: u64 = 1 << 30;
pub(crate) const COUNT_LIMIT: usize = 20_000;

/// Validate the same portable relative path namespace on all platforms.
pub fn safe_relative_name(raw: &str) -> Result<String> {
    let name: String = raw.replace('\\', "/").nfc().collect();
    if name.is_empty() || name.chars().count() > 1024 || name.split('/').count() > 64 {
        return Err(invalid("Plugin package contains an invalid path"));
    }
    for part in name.split('/') {
        if matches!(part, "" | "." | "..") {
            return Err(invalid(format!("Unsafe path in plugin package: {raw:?}")));
        }
        if part.chars().count() > 240
            || part.ends_with([' ', '.'])
            || part.contains([':', '<', '>', '"', '|', '?', '*'])
            || part.chars().any(char::is_control)
        {
            return Err(invalid(format!(
                "Non-portable path in plugin package: {raw:?}"
            )));
        }
        let stem = part
            .split('.')
            .next()
            .unwrap_or_default()
            .trim_end()
            .to_ascii_lowercase();
        if matches!(
            stem.as_str(),
            "con" | "prn" | "aux" | "nul" | "clock$" | "conin$" | "conout$"
        ) || stem
            .strip_prefix("com")
            .or_else(|| stem.strip_prefix("lpt"))
            .is_some_and(|n| {
                matches!(
                    n,
                    "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
                )
            })
        {
            return Err(invalid(format!(
                "Reserved filename in plugin package: {raw:?}"
            )));
        }
    }
    Ok(name)
}

#[derive(Default)]
pub(crate) struct Budget {
    seen: HashSet<String>,
    count: usize,
    bytes: u64,
}
impl Budget {
    pub fn add(&mut self, raw: &str, size: u64, dir: bool) -> Result<String> {
        let name = safe_relative_name(raw)?;
        if !self.seen.insert(name.chars().default_case_fold().collect()) {
            return Err(invalid(format!(
                "Duplicate or case-colliding package path: {name}"
            )));
        }
        if size > FILE_LIMIT {
            return Err(invalid(format!(
                "Plugin file exceeds the 256 MiB limit: {name}"
            )));
        }
        self.bytes += size;
        self.count += usize::from(!dir);
        if self.count > COUNT_LIMIT || self.seen.len() > COUNT_LIMIT * 2 || self.bytes > TOTAL_LIMIT
        {
            return Err(invalid(
                "Plugin package exceeds file count or 1 GiB expanded limit",
            ));
        }
        Ok(name)
    }
}

pub(crate) fn link(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if metadata.file_attributes() & 0x400 != 0 {
            return true;
        }
    }
    metadata.is_symlink()
}

pub(crate) fn real_directory(path: &Path) -> Result<()> {
    let meta = path.symlink_metadata()?;
    if !meta.is_dir() || link(&meta) {
        return Err(invalid("Expected a directory without symbolic links"));
    }
    Ok(())
}

pub(crate) struct Entry {
    pub path: PathBuf,
    pub name: String,
    pub size: u64,
}

pub(crate) fn files(root: &Path) -> Result<Vec<Entry>> {
    real_directory(root)?;
    let mut budget = Budget::default();
    let mut files = Vec::new();
    for entry in WalkDir::new(root).min_depth(1).follow_root_links(false) {
        let entry = entry.map_err(io::Error::from)?;
        let path = entry.path();
        let meta = path.symlink_metadata()?;
        if link(&meta) || !(meta.is_dir() || meta.is_file()) {
            return Err(invalid(
                "Symbolic links and special files are not allowed in plugin packages",
            ));
        }
        let relative = path
            .strip_prefix(root)
            .ok()
            .and_then(Path::to_str)
            .ok_or_else(|| invalid("Invalid plugin directory path"))?;
        let name = budget.add(
            relative,
            if meta.is_dir() { 0 } else { meta.len() },
            meta.is_dir(),
        )?;
        if meta.is_file() {
            files.push(Entry {
                path: path.to_owned(),
                name,
                size: meta.len(),
            });
        }
    }
    // pathlib.Path compares components, case-insensitively on Windows.
    #[cfg(windows)]
    files.sort_by_cached_key(|e| e.path.to_string_lossy().to_lowercase().replace('\\', "\0"));
    #[cfg(not(windows))]
    files.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(files)
}

pub fn sha256_file(path: &Path) -> Result<String> {
    let mut hash = Sha256::new();
    io::copy(&mut File::open(path)?, &mut hash)?;
    Ok(format!("{:x}", hash.finalize()))
}

pub fn sha256_directory(root: &Path) -> Result<String> {
    Ok(hashes(root)?.0)
}

// Preserve the historical digest externally. Internally also bind the size of each
// file, so moving a boundary between two files always invalidates a staged preview.
pub(crate) fn hashes(root: &Path) -> Result<(String, String)> {
    let mut hash = Sha256::new();
    let mut seal = Sha256::new();
    let mut buf = vec![0; 64 * 1024];
    for entry in files(root)? {
        let raw = entry
            .path
            .strip_prefix(root)
            .ok()
            .and_then(Path::to_str)
            .ok_or_else(|| invalid("Invalid plugin path"))?
            .replace(std::path::MAIN_SEPARATOR, "/");
        for h in [&mut hash, &mut seal] {
            h.update((raw.len() as u32).to_be_bytes());
            h.update(raw.as_bytes());
        }
        seal.update(entry.size.to_be_bytes());
        let mut remaining = entry.size;
        let mut file = File::open(entry.path)?;
        loop {
            let n = file.read(&mut buf)?;
            if n == 0 {
                break;
            }
            remaining = remaining
                .checked_sub(n as u64)
                .ok_or_else(|| invalid("File grew during hashing"))?;
            hash.update(&buf[..n]);
            seal.update(&buf[..n]);
        }
        if remaining != 0 {
            return Err(invalid("Plugin file size changed while hashing"));
        }
    }
    Ok((
        format!("{:x}", hash.finalize()),
        format!("{:x}", seal.finalize()),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn path_boundaries() {
        for path in [
            "",
            "/path",
            "../zip",
            "a/../b",
            "a\\..\\b",
            "c:test",
            "con.TXT",
            "com¹",
            "a/b.",
            "a/b ",
            "a*/b",
            "a\x00b",
            &"a/".repeat(65),
        ] {
            assert!(safe_relative_name(path).is_err(), "{path}");
        }
        let mut b = Budget::default();
        b.add("straße/a", 1, false).unwrap();
        assert!(b.add("STRASSE\\a", 1, false).is_err());
        b.add("é", 1, false).unwrap();
        assert!(b.add("e\u{301}", 1, false).is_err());
        assert!(b.add("big", FILE_LIMIT + 1, false).is_err());
    }
}
