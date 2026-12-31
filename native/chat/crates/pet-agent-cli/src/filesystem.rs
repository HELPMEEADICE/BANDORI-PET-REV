//! Read-only MCP service. Roots are fixed at startup, never by a model call.
//! Directory enumeration never follows a link to another tree.
use crate::Result;
use serde_json::{json, Value};
use std::{
    collections::BinaryHeap,
    fs::{self, File, Metadata},
    io::Read,
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};

pub struct Filesystem {
    roots: Vec<PathBuf>,
}
const MAX_CHARS: usize = 100_000;

fn expand_home(path: &Path) -> PathBuf {
    if let Ok(relative) = path.strip_prefix("~") {
        if let Some(home) = std::env::home_dir() {
            return home.join(relative);
        }
    }
    path.to_owned()
}

fn limit(args: &Value, key: &str, default: usize, max: usize) -> usize {
    let Some(raw) = args.get(key) else {
        return default;
    };
    let v = raw
        .as_f64()
        .or_else(|| raw.as_str()?.parse().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(1.);
    (v.round_ties_even() as usize).clamp(1, max)
}

impl Filesystem {
    pub fn new(roots: impl IntoIterator<Item = PathBuf>) -> Result<Self> {
        let roots = roots
            .into_iter()
            .filter(|v| !v.as_os_str().is_empty())
            .filter_map(|v| expand_home(&v).canonicalize().ok())
            .filter(|v| v.is_dir())
            .collect::<Vec<_>>();
        if roots.is_empty() {
            return Err("No valid allowed roots were configured for filesystem MCP server".into());
        }
        Ok(Self { roots })
    }
    fn allowed(&self, p: &Path) -> bool {
        self.roots.iter().any(|root| p.starts_with(root))
    }
    fn resolve(&self, raw: &str) -> Result<PathBuf> {
        let candidate = expand_home(Path::new(raw.trim()));
        let candidate = if candidate.is_absolute() {
            candidate
        } else {
            self.roots[0].join(candidate)
        };
        let resolved = candidate
            .canonicalize()
            .map_err(|_| "Path does not exist")?;
        if !self.allowed(&resolved) {
            return Err("Path is outside allowed roots".into());
        }
        Ok(resolved)
    }
    fn display(&self, path: &Path) -> String {
        self.roots
            .iter()
            .find_map(|root| path.strip_prefix(root).ok())
            .unwrap_or(path)
            .to_string_lossy()
            .replace('\\', "/")
    }
    pub fn call(&self, name: &str, args: &Value) -> Result<String> {
        let raw = args["path"].as_str().unwrap_or_default();
        match name {
            "list_directory" => self.list(&self.resolve(raw)?, limit(args, "limit", 200, 1000)),
            "read_text_file" => self.read(
                &self.resolve(raw)?,
                limit(args, "max_chars", 20_000, MAX_CHARS),
            ),
            "search_files" => {
                let query = args["query"]
                    .as_str()
                    .unwrap_or_default()
                    .trim()
                    .to_lowercase();
                if query.is_empty() {
                    return Err("query is required".into());
                }
                self.search(&self.resolve(raw)?, &query, limit(args, "limit", 100, 1000))
            }
            _ => Err(format!("Unknown tool: {name}")),
        }
    }

    fn child(&self, entry: &fs::DirEntry) -> Option<(PathBuf, Metadata)> {
        let path = entry.path();
        let kind = entry.file_type().ok()?;
        if !kind.is_dir() && !kind.is_file() {
            return None;
        }
        let resolved = path.canonicalize().ok()?;
        // Skip reparse points, junctions and symbolic links even on systems
        // where the directory API reports them as ordinary directories.
        if resolved != path || !self.allowed(&resolved) {
            return None;
        }
        let meta = entry.metadata().ok()?;
        Some((path, meta))
    }
    fn list(&self, path: &Path, max: usize) -> Result<String> {
        // Only the first max sorted entries are needed, even for huge roots.
        let mut entries = BinaryHeap::with_capacity(max + 1);
        let dir = fs::read_dir(path).map_err(|_| "Cannot read directory")?;
        for entry in dir.flatten() {
            let Some((path, meta)) = self.child(&entry) else {
                continue;
            };
            let name = entry.file_name().to_string_lossy().into_owned();
            let modified = meta
                .modified()
                .ok()
                .and_then(|v| v.duration_since(UNIX_EPOCH).ok())
                .map_or(0, |d| d.as_secs());
            entries.push((
                !meta.is_dir(),
                name.to_lowercase(),
                name,
                self.display(&path),
                meta.len(),
                modified,
            ));
            if entries.len() > max {
                entries.pop();
            }
        }
        let output=entries.into_sorted_vec().into_iter().map(|(file,_,name,path,size,modified)|
            json!({"name":name,"path":path,"type":if file{"file"}else{"directory"},"size":size,"modified":modified})).collect::<Vec<_>>();
        serde_json::to_string_pretty(&output).map_err(|_| "Invalid directory result".into())
    }
    fn search(&self, path: &Path, query: &str, max: usize) -> Result<String> {
        let mut stack = vec![fs::read_dir(path).map_err(|_| "Cannot read directory")?];
        let mut matches = vec![];
        while let Some(dir) = stack.last_mut() {
            let Some(entry) = dir.next() else {
                stack.pop();
                continue;
            };
            let Ok(entry) = entry else {
                continue;
            };
            let Some((path, meta)) = self.child(&entry) else {
                continue;
            };
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.to_lowercase().contains(query) {
                matches.push(json!({"name":name,"path":self.display(&path),"type":if meta.is_dir(){"directory"}else{"file"}}));
                if matches.len() >= max {
                    break;
                }
            }
            if meta.is_dir() {
                if stack.len() >= 256 {
                    return Err("Directory nesting limit exceeded".into());
                }
                if let Ok(children) = fs::read_dir(path) {
                    stack.push(children);
                }
            }
        }
        serde_json::to_string_pretty(&matches).map_err(|_| "Invalid search result".into())
    }
    fn read(&self, path: &Path, max: usize) -> Result<String> {
        if !path.is_file() {
            return Err("Not a regular file".into());
        }
        let file = File::open(path).map_err(|_| "Cannot open file")?;
        if !file.metadata().is_ok_and(|m| m.is_file()) || !self.verify(&file, path) {
            return Err("Path is outside allowed roots".into());
        }
        read_text(file, max)
    }

    #[cfg(windows)]
    fn verify(&self, file: &File, _path: &Path) -> bool {
        use std::{
            ffi::OsString,
            os::windows::{ffi::OsStringExt, io::AsRawHandle},
        };
        use windows_sys::Win32::Storage::FileSystem::GetFinalPathNameByHandleW;
        let mut name = vec![0u16; 32768];
        // SAFETY: File owns this valid handle for the entire call. The buffer
        // has the declared number of writable UTF-16 code units.
        let n = unsafe {
            GetFinalPathNameByHandleW(
                file.as_raw_handle(),
                name.as_mut_ptr(),
                name.len() as u32,
                0,
            )
        } as usize;
        n > 0 && n < name.len() && self.allowed(Path::new(&OsString::from_wide(&name[..n])))
    }

    #[cfg(unix)]
    fn verify(&self, file: &File, path: &Path) -> bool {
        use std::os::unix::fs::MetadataExt;
        let Ok(real) = path.canonicalize() else {
            return false;
        };
        if !self.allowed(&real) {
            return false;
        }
        let (Ok(opened), Ok(current)) = (file.metadata(), real.metadata()) else {
            return false;
        };
        (opened.dev(), opened.ino()) == (current.dev(), current.ino())
    }
}

/// UTF-8 scalar values occupy at most four bytes. Include one extra character
/// to distinguish exact limits, normalize CRLF and preserve replacement chars.
fn read_text(reader: impl Read, max: usize) -> Result<String> {
    let mut bytes = Vec::new();
    reader
        .take(((max + 1) * 4) as u64)
        .read_to_end(&mut bytes)
        .map_err(|_| "Cannot read file")?;
    let decoded = String::from_utf8_lossy(&bytes)
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let mut chars = decoded.chars();
    let mut result = chars.by_ref().take(max).collect::<String>();
    if chars.next().is_some() {
        result.push_str(&format!("\n\n[truncated to {max} characters]"));
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn utf8_size_and_crlf_limit_measure_characters() {
        assert_eq!(read_text("🐈\r\n好".as_bytes(), 3).unwrap(), "🐈\n好");
        assert_eq!(
            read_text("🐈\r\n好".as_bytes(), 2).unwrap(),
            "🐈\n\n\n[truncated to 2 characters]"
        );
        let mut source = std::io::repeat(b'x').take(200 * 1024 * 1024);
        assert!(read_text(&mut source, MAX_CHARS)
            .unwrap()
            .ends_with("[truncated to 100000 characters]"));
        assert_eq!(
            source.limit(),
            200 * 1024 * 1024 - ((MAX_CHARS + 1) * 4) as u64
        );
    }
    #[test]
    fn only_explicit_roots_are_eligible() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("猫 home");
        fs::create_dir(&root).unwrap();
        fs::write(root.join("例.txt"), "中文🐈").unwrap();
        fs::write(dir.path().join("outside.txt"), "private").unwrap();
        assert!(Filesystem::new([]).is_err());
        let fs = Filesystem::new([root.clone()]).unwrap();
        assert!(fs
            .call("read_text_file", &json!({"path":"../outside.txt"}))
            .unwrap_err()
            .contains("outside allowed roots"));
        assert_eq!(
            fs.call("read_text_file", &json!({"path":"例.txt"}))
                .unwrap(),
            "中文🐈"
        );
        assert!(fs
            .call("search_files", &json!({"query":"TXT"}))
            .unwrap()
            .contains("例.txt"));
        assert!(fs
            .call("list_directory", &json!({}))
            .unwrap()
            .contains("例.txt"));
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(dir.path().join("outside.txt"), root.join("link")).unwrap();
            assert!(fs.call("read_text_file", &json!({"path":"link"})).is_err());
            assert!(!fs
                .call("list_directory", &json!({}))
                .unwrap()
                .contains("link"));
        }
    }
}
