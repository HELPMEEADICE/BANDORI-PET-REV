//! Save transactions for the shared settings document.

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
        Ok(Self {
            path,
            _lock: Self::lock(path)?,
        })
    }

    /// The owner must keep draining IPC while another process owns the lock.
    /// Callers can report contention to an editor or retry on a later tick.
    pub fn try_begin(path: &'a Path) -> io::Result<Self> {
        let file = Self::marker(path)?;
        FileExt::try_lock_exclusive(&file).map_err(|err| {
            if err.raw_os_error() == fs2::lock_contended_error().raw_os_error()
                || err.kind() == io::ErrorKind::WouldBlock
            {
                io::Error::new(io::ErrorKind::WouldBlock, "configuration busy")
            } else {
                err
            }
        })?;
        Ok(Self { path, _lock: file })
    }

    fn marker(path: &Path) -> io::Result<File> {
        let mut lock_name = path.as_os_str().to_os_string();
        lock_name.push(".lock");
        let lock_path = Path::new(&lock_name);
        if let Some(parent) = lock_path.parent() {
            fs::create_dir_all(parent)?;
        }
        OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(lock_path)
    }

    /// Readers and writers must lock the same marker across atomic replacements.
    pub fn lock(path: &Path) -> io::Result<File> {
        let lock = Self::marker(path)?;
        let deadline = Instant::now() + Duration::from_secs(10);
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
                    format!("Timed out waiting for config lock: {}.lock", path.display()),
                ));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Ok(lock)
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
        self.commit_and_inspect(bytes, |_| ())
    }

    /// A caller with its own deadline retries after releasing the lock.
    /// Never sleep through Windows sharing violations on an event loop.
    pub fn try_commit_and_inspect<T>(
        self,
        bytes: &[u8],
        inspect: impl FnOnce(&Path) -> T,
    ) -> Result<T, ConfigError> {
        write_atomic(self.path, bytes, 1, 0)?;
        Ok(inspect(self.path))
    }

    /// Capture the committed file identity before another writer can replace it.
    pub fn commit_and_inspect<T>(
        self,
        bytes: &[u8],
        inspect: impl FnOnce(&Path) -> T,
    ) -> Result<T, ConfigError> {
        write_atomic(self.path, bytes, 25, 200)?;
        Ok(inspect(self.path))
    }
}

impl Drop for AppConfigTransaction<'_> {
    fn drop(&mut self) {
        // On Unix, closing one descriptor does not release a flock while a
        // duplicate (e.g. inherited by a concurrently spawned child) is alive.
        // Explicitly end the transaction's lock lifetime before closing it.
        let _ = FileExt::unlock(&self._lock);
    }
}

pub struct AppConfigSnapshots<'a, M> {
    pub pending: &'a M,
    pub loaded: &'a M,
    pub current: &'a M,
    /// An accepted settings command specifies values, not a diff against `loaded`.
    pub patch: Option<&'a M>,
}

/// Merge the known top-level settings in their default order. The binding
/// supplies comparisons and boolean coercion in the caller's value model.
pub fn merge_app_document<M, V: Clone, E>(
    defaults: impl IntoIterator<Item = (String, V)>,
    snapshots: AppConfigSnapshots<'_, M>,
    get: impl Fn(&M, &str) -> Result<Option<V>, E>,
    equal: impl Fn(&V, &V) -> Result<bool, E>,
) -> Result<Vec<(String, V)>, E> {
    defaults
        .into_iter()
        .map(|(key, default)| {
            if let Some(patch) = snapshots.patch {
                if let Some(value) = get(patch, &key)? {
                    return Ok((key, value));
                }
            }
            let pending = get(snapshots.pending, &key)?.unwrap_or_else(|| default.clone());
            let loaded = get(snapshots.loaded, &key)?.unwrap_or_else(|| default.clone());
            let current = get(snapshots.current, &key)?;
            let value = if key == "screen_awareness_display_mode" && current.is_none() {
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

    #[cfg(unix)]
    #[test]
    fn transaction_releases_lock_even_when_descriptor_is_duplicated() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("config.json");
        let transaction = AppConfigTransaction::begin(&path).unwrap();
        let duplicate = transaction._lock.try_clone().unwrap();

        // A live transaction must still reject a genuinely competing writer.
        assert_eq!(
            AppConfigTransaction::try_begin(&path).err().unwrap().kind(),
            io::ErrorKind::WouldBlock
        );
        transaction
            .commit_and_inspect(br#"{}"#, |committed| {
                assert_eq!(fs::read(committed).unwrap(), b"{}");
                assert_eq!(
                    AppConfigTransaction::try_begin(&path).err().unwrap().kind(),
                    io::ErrorKind::WouldBlock
                );
            })
            .unwrap();

        // The duplicated descriptor is intentionally alive until after the
        // next acquisition, modelling the fork/dup lock lifetime.
        let next = AppConfigTransaction::try_begin(&path).unwrap();
        drop(duplicate);
        assert_eq!(
            AppConfigTransaction::try_begin(&path).err().unwrap().kind(),
            io::ErrorKind::WouldBlock
        );
        drop(next);
        assert!(AppConfigTransaction::try_begin(&path).is_ok());
    }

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
