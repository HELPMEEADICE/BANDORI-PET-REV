use crate::{storage_path, CoreError};
use fs2::FileExt;
use serde_json::{json, Value};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::Path,
    time::{Duration, Instant},
};

const STORAGE_LIMIT: usize = 1024 * 1024;
const STATE_LIMIT: usize = 128 * 1024 * 1024;

fn io_error(code: &'static str, msg: &str, err: io::Error) -> CoreError {
    CoreError {
        code,
        message: msg.to_owned(),
        errno: err.raw_os_error(),
    }
}
fn state_error(err: io::Error) -> CoreError {
    io_error("state_error", "Could not access plugin state", err)
}

fn lock(path: &Path) -> Result<File, CoreError> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(state_error)?;
    }
    crate::paths::no_redirect(path)?;
    let file = OpenOptions::new()
        .read(true)
        .append(true)
        .create(true)
        .open(path)
        .map_err(state_error)?;
    let start = Instant::now();
    loop {
        match file.try_lock_exclusive() {
            Ok(()) => return Ok(file),
            Err(e) if e.raw_os_error() == fs2::lock_contended_error().raw_os_error() => {
                if start.elapsed() >= Duration::from_secs(10) {
                    return Err(CoreError::new(
                        "lock_timeout",
                        "Timed out waiting for plugin state lock",
                    ));
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => return Err(state_error(e)),
        }
    }
}

/// Hold the returned file across a short native read/check/write transaction.
pub fn lock_state(path: &Path) -> Result<File, CoreError> {
    lock(&path.with_extension("json.lock"))
}

fn read(path: &Path, limit: usize) -> io::Result<Option<Vec<u8>>> {
    // Check before opening so a FIFO or device cannot block the host.
    match fs::symlink_metadata(path) {
        Ok(meta) if !meta.is_file() => return Err(io::ErrorKind::InvalidData.into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e),
        Ok(_) => {}
    }
    let file = match File::open(path) {
        Ok(file) => file,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(err),
    };
    if !file.metadata()?.is_file() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut data = vec![];
    file.take(limit as u64 + 1).read_to_end(&mut data)?;
    if data.len() > limit {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(Some(data))
}

fn parse(data: &[u8]) -> Option<Value> {
    serde_json::from_slice(data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data)).ok()
}

fn replace(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let parent = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
    fs::create_dir_all(parent)?;
    let mut temp = tempfile::NamedTempFile::new_in(parent)?;
    temp.write_all(bytes)?;
    temp.as_file().sync_all()?;
    // Windows scanners and concurrent readers can briefly prevent a rename
    // even after the new file has been flushed. Retry the very same sealed
    // file, keeping the existing document intact on permanent failures.
    #[cfg(windows)]
    {
        let mut backoff = [1, 2, 4, 8, 16, 32].into_iter();
        loop {
            match temp.persist(path) {
                Ok(_) => break,
                Err(err) if matches!(err.error.raw_os_error(), Some(5 | 32 | 33)) => {
                    let Some(delay) = backoff.next() else {
                        return Err(err.error);
                    };
                    temp = err.file;
                    std::thread::sleep(Duration::from_millis(delay));
                }
                Err(err) => return Err(err.error),
            }
        }
    }
    #[cfg(not(windows))]
    temp.persist(path).map_err(|err| err.error)?;
    Ok(())
}

pub fn load_state(path: &Path) -> Result<Value, CoreError> {
    let mut state = json!({"schema_version":1,"plugins":{},"trusted_publishers":{},"native_safe_mode":false,"native_startup_journal":{}});
    if let Some(bytes) = read(path, STATE_LIMIT).map_err(state_error)? {
        let raw = parse(&bytes).ok_or_else(|| {
            CoreError::new(
                "state_error",
                "Could not read plugin state: invalid UTF-8 JSON",
            )
        })?;
        let Value::Object(fields) = raw else {
            return Err(CoreError::new(
                "state_error",
                "Plugin state root must be an object",
            ));
        };
        for (key, value) in fields {
            state[key] = value;
        }
        for k in ["plugins", "trusted_publishers"] {
            if !state[k].is_object() {
                state[k] = json!({});
            }
        }
    }
    Ok(state)
}

// Files written by this crate must also fit serde_json's read-side nesting budget.
fn readable(value: &Value, depth: usize) -> bool {
    match value {
        Value::Object(items) => depth < 127 && items.values().all(|v| readable(v, depth + 1)),
        Value::Array(items) => depth < 127 && items.iter().all(|v| readable(v, depth + 1)),
        _ => true,
    }
}

pub fn save_state(path: &Path, mut state: Value) -> Result<(), CoreError> {
    if !state.is_object() {
        return Err(CoreError::new(
            "state_error",
            "Plugin state root must be an object",
        ));
    }
    if !readable(&state, 0) {
        return Err(CoreError::new(
            "state_error",
            "Plugin state nesting limit exceeded",
        ));
    }
    state["schema_version"] = json!(1);
    state.sort_all_objects();
    let bytes = serde_json::to_vec_pretty(&state)
        .map_err(|_| CoreError::new("state_error", "Could not serialize plugin state"))?;
    if bytes.len() > STATE_LIMIT {
        return Err(CoreError::new(
            "state_error",
            "Plugin state exceeds 128 MiB",
        ));
    }
    replace(path, &bytes).map_err(state_error)
}

pub fn read_storage(data: &Path, plugin: &str) -> Result<Value, CoreError> {
    let path = storage_path(data, plugin)?;
    let Some(bytes) = read(&path, STORAGE_LIMIT + 3).map_err(|err| {
        io_error(
            "storage_read_error",
            "Plugin storage could not be read",
            err,
        )
    })?
    else {
        return Ok(json!({}));
    };
    parse(&bytes).filter(Value::is_object).ok_or_else(|| {
        CoreError::new(
            "storage_corrupt",
            "Plugin storage is not a valid JSON object",
        )
    })
}

/// Serialize read-modify-write across host processes, leaving no sidecar in the plugin directory.
pub fn storage_call(
    data: &Path,
    plugin: &str,
    method: &str,
    key: &str,
    value: Value,
) -> Result<Value, CoreError> {
    if method != "storage.keys" && (key.is_empty() || key.chars().count() > 128) {
        return Err(CoreError::new(
            "invalid_params",
            "Storage key must be 1-128 characters",
        ));
    }
    let path = storage_path(data, plugin)?;
    let _lock = lock(&data.join(format!(".{plugin}.storage.lock")))?;
    let mut storage = read_storage(data, plugin)?;
    match method {
        "storage.get" => return Ok(storage[key].clone()),
        "storage.keys" => {
            let mut keys: Vec<_> = storage
                .as_object()
                .into_iter()
                .flat_map(|obj| obj.keys())
                .collect();
            keys.sort_unstable();
            return Ok(json!(keys));
        }
        "storage.set" => storage[key] = value,
        "storage.delete" => {
            if let Some(entries) = storage.as_object_mut() {
                entries.shift_remove(key);
            }
        }
        _ => return Err(CoreError::new("method_not_found", "Unknown storage method")),
    }
    if !readable(&storage, 0) {
        return Err(CoreError::new(
            "storage_limit",
            "Plugin storage nesting limit exceeded",
        ));
    }
    let payload = serde_json::to_vec_pretty(&storage)
        .map_err(|_| CoreError::new("storage_write_error", "Cannot serialize plugin storage"))?;
    if payload.len() > STORAGE_LIMIT {
        return Err(CoreError::new(
            "storage_limit",
            "Plugin storage exceeds 1 MiB",
        ));
    }
    replace(&path, &payload)
        .map_err(|e| io_error("storage_write_error", "Could not save plugin storage", e))?;
    Ok(json!({"ok":true}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn atomic_state() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("plugins.json");
        let _lock = lock_state(&path).unwrap();
        let mut state = load_state(&path).unwrap();
        state["unknown"] = json!(true);
        save_state(&path, state.clone()).unwrap();
        assert_eq!(load_state(&path).unwrap(), state);
        fs::write(&path, "[]").unwrap();
        assert!(load_state(&path).is_err());
    }
    #[test]
    fn oversized_or_deep_storage_preserves_existing_bytes() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        storage_call(root, "abc", "storage.set", "x", json!(1)).unwrap();
        let mut deep = json!(1);
        for _ in 0..127 {
            deep = Value::Array(vec![deep]);
        }
        for value in [deep, Value::String("a".repeat(STORAGE_LIMIT))] {
            let err = storage_call(root, "abc", "storage.set", "x", value).unwrap_err();
            assert_eq!(err.code, "storage_limit");
            assert_eq!(read_storage(root, "abc").unwrap(), json!({"x":1}));
        }
    }
    #[test]
    fn concurrent_storage_and_isolation() {
        let tmp = tempfile::tempdir().unwrap();
        let data = tmp.path();
        std::thread::scope(|scope| {
            for i in 0..10 {
                scope.spawn(move || {
                    storage_call(data, "abc", "storage.set", &i.to_string(), json!(i)).unwrap()
                });
            }
        });
        assert_eq!(
            read_storage(data, "abc")
                .unwrap()
                .as_object()
                .unwrap()
                .len(),
            10
        );
        assert_eq!(read_storage(data, "xyz").unwrap(), json!({}));
        let path = storage_path(data, "abc").unwrap();
        fs::write(&path, "bad").unwrap();
        let err = storage_call(data, "abc", "storage.set", "x", json!(true)).unwrap_err();
        assert_eq!(err.code, "storage_corrupt");
        assert_eq!(fs::read(path).unwrap(), b"bad");
    }

    #[cfg(windows)]
    #[test]
    fn transient_reader_does_not_lose_a_write() {
        use std::os::windows::fs::OpenOptionsExt;
        let folder = tempfile::tempdir().unwrap();
        let path = folder.path().join("state.json");
        replace(&path, b"old").unwrap();
        // Simulate a reader that denies FILE_SHARE_DELETE until close.
        let file = OpenOptions::new()
            .read(true)
            .share_mode(3)
            .open(&path)
            .unwrap();
        let reader = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(18));
            drop(file);
        });
        replace(&path, b"new").unwrap();
        reader.join().unwrap();
        assert_eq!(fs::read(path).unwrap(), b"new");
    }
}
