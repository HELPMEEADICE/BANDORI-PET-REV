//! Stage each write beside its destination. Failed writes and cancelled
//! downloads drop the temporary file without touching the previous version.
#[cfg(feature = "release-check")]
mod check;
#[cfg(feature = "release-check")]
pub use check::check;
pub mod release;
use sha2::{Digest, Sha256};
use std::{
    io::{self, Write},
    path::{Path, PathBuf},
};
use tempfile::NamedTempFile;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error("The update download is incomplete: expected {0} bytes, received {1} bytes.")]
    Size(u64, u64),
    #[error("The update download failed SHA-256 verification: expected {0}, received {1}.")]
    Digest(String, String),
}

pub struct Download {
    target: PathBuf,
    file: NamedTempFile,
    size: u64,
    expected: String,
    hash: Sha256,
    received: u64,
}

fn stage(target: &Path) -> io::Result<NamedTempFile> {
    NamedTempFile::new_in(target.parent().ok_or(io::ErrorKind::InvalidInput)?)
}

fn publish(file: NamedTempFile, target: &Path) -> io::Result<()> {
    file.as_file().sync_all()?;
    file.persist(target).map_err(|e| e.error)?;
    Ok(())
}

pub fn save_package(target: &Path, bytes: &[u8]) -> io::Result<()> {
    let mut file = stage(target)?;
    file.write_all(bytes)?;
    publish(file, target)
}

impl Download {
    pub fn new(target: PathBuf, size: u64, expected: String) -> io::Result<Self> {
        let file = stage(&target)?;
        Ok(Self {
            target,
            file,
            size,
            expected,
            hash: Sha256::new(),
            received: 0,
        })
    }

    pub fn append(&mut self, chunk: &[u8]) -> Result<(), Error> {
        let count = self.received.saturating_add(chunk.len() as u64);
        if self.size > 0 && count > self.size {
            return Err(Error::Size(self.size, count));
        }
        self.file.write_all(chunk)?;
        self.hash.update(chunk);
        self.received = count;
        Ok(())
    }

    pub fn finish(self) -> Result<(), Error> {
        if self.size > 0 && self.size != self.received {
            return Err(Error::Size(self.size, self.received));
        }
        let actual = format!("{:x}", self.hash.finalize());
        if self.expected != actual {
            return Err(Error::Digest(self.expected, actual));
        }
        publish(self.file, &self.target)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn independent_downloads_publish_only_verified_files() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("data");
        save_package(&target, b"old").unwrap();
        let digest = format!("{:x}", Sha256::digest(b"new"));
        let mut valid = Download::new(target.clone(), 3, digest.clone()).unwrap();
        let mut broken = Download::new(target.clone(), 3, digest).unwrap();
        valid.append(b"ne").unwrap();
        broken.append(b"bad").unwrap();
        assert!(matches!(broken.finish(), Err(Error::Digest(..))));
        assert_eq!(std::fs::read(&target).unwrap(), b"old");
        valid.append(b"w").unwrap();
        valid.finish().unwrap();
        assert_eq!(std::fs::read(&target).unwrap(), b"new");
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    fn failed_replace_cleans_staging_file() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("folder");
        std::fs::create_dir(&target).unwrap();
        assert!(save_package(&target, b"bad").is_err());
        assert!(target.is_dir());
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    }
}
