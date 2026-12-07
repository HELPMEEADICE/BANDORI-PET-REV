//! Save transactions for the Python application's shared settings document.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::path::Path;
use std::time::{Duration, Instant};

use fs2::FileExt;

use crate::store::write_atomic;
use crate::ConfigError;

pub struct AppConfigTransaction<'a> {
    path: &'a Path,
    _lock: File,
}

impl<'a> AppConfigTransaction<'a> {
    pub fn begin(path: &'a Path) -> io::Result<Self> {
        let mut lock_name = path.as_os_str().to_os_string();
        lock_name.push(".lock");
        let lock_path = Path::new(&lock_name);
        if let Some(parent) = lock_path.parent() {
            fs::create_dir_all(parent)?;
        }
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(lock_path)?;
        let deadline = Instant::now() + Duration::from_secs(10);
        // flock on Unix and an overlapping byte-range lock on Windows both
        // contend with the Python reader's lock on this same file.
        while let Err(error) = FileExt::try_lock_exclusive(&lock) {
            if error.raw_os_error() != fs2::lock_contended_error().raw_os_error()
                && error.kind() != io::ErrorKind::WouldBlock
                && error.kind() != io::ErrorKind::Interrupted
            {
                return Err(error);
            }
            if Instant::now() >= deadline {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    format!("Timed out waiting for config lock: {}", lock_path.display()),
                ));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Ok(Self { path, _lock: lock })
    }

    /// A missing document or a transient I/O error with a previously loaded
    /// snapshot uses the snapshot as the disk version.
    pub fn read_current(&self, loaded_from_file: bool) -> io::Result<Option<Vec<u8>>> {
        match fs::read(self.path) {
            Ok(bytes) => Ok(Some(bytes)),
            Err(error)
                if loaded_from_file
                    || error.kind() == io::ErrorKind::NotFound
                    || matches!(self.path.try_exists(), Ok(false)) =>
            {
                Ok(None)
            }
            Err(error) => Err(error),
        }
    }

    pub fn commit(self, bytes: &[u8]) -> Result<(), ConfigError> {
        write_atomic(self.path, bytes, 25, 200)
    }
}

pub struct AppConfigSnapshots<'a, M> {
    pub pending: &'a M,
    pub loaded: &'a M,
    pub current: &'a M,
}

/// Merge the known top-level settings in their default order. The binding
/// supplies comparisons and boolean coercion in the caller's value model.
pub fn merge_app_document<M, V: Clone, E>(
    defaults: impl IntoIterator<Item = (String, V)>,
    snapshots: AppConfigSnapshots<'_, M>,
    get: impl Fn(&M, &str) -> Result<Option<V>, E>,
    equal: impl Fn(&V, &V) -> Result<bool, E>,
    truthy: impl Fn(&V) -> Result<bool, E>,
    boolean: impl Fn(bool) -> V,
) -> Result<Vec<(String, V)>, E> {
    let legacy_awareness = get(snapshots.current, "desktop_state_awareness_enabled")?
        .as_ref()
        .map(&truthy)
        .transpose()?
        .unwrap_or(false);
    defaults
        .into_iter()
        .map(|(key, default)| {
            let pending = get(snapshots.pending, &key)?.unwrap_or_else(|| default.clone());
            let loaded = get(snapshots.loaded, &key)?.unwrap_or_else(|| default.clone());
            let current = get(snapshots.current, &key)?;
            let value = if key == "screen_awareness_enabled" && legacy_awareness {
                boolean(truthy(&pending)?)
            } else if key == "screen_awareness_display_mode" && current.is_none() {
                pending
            } else {
                let current = current.unwrap_or(default);
                if equal(&pending, &loaded)? && !equal(&current, &loaded)? {
                    current
                } else {
                    pending
                }
            };
            Ok((key, value))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn read_error_requires_a_previously_loaded_snapshot() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("config.json");
        fs::create_dir(&path).unwrap();

        let transaction = AppConfigTransaction::begin(&path).unwrap();
        assert!(transaction.read_current(false).is_err());
        assert_eq!(transaction.read_current(true).unwrap(), None);
    }
}
