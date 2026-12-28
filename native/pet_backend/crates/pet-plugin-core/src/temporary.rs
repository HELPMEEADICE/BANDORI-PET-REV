use crate::{
    paths::{data_root, no_redirect},
    CoreError,
};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::{Read, Seek, SeekFrom, Write},
    path::Path,
    time::{Duration, Instant},
};

const TTL: Duration = Duration::from_secs(600);
const MAX_CHUNK: usize = 512 * 1024;

fn missing() -> CoreError {
    CoreError::new(
        "not_found",
        "Temporary file reference is unknown or expired",
    )
}
fn io_error(err: std::io::Error) -> CoreError {
    CoreError {
        code: "temporary_io",
        message: "Temporary file could not be accessed".into(),
        errno: err.raw_os_error(),
    }
}

struct Entry {
    file: File,
    created: Instant,
    len: u64,
}

/// Unnamed host handles remain bound to one plugin and cannot be redirected by renaming a file.
#[derive(Default)]
pub struct TemporaryFiles {
    files: HashMap<String, HashMap<String, Entry>>,
}

impl TemporaryFiles {
    pub fn store(
        &mut self,
        data: &Path,
        plugin: &str,
        reference: &str,
        payload: &[u8],
    ) -> Result<(), CoreError> {
        let root = data_root(data, plugin)?.join("temp");
        no_redirect(&root)?;
        fs::create_dir_all(&root).map_err(io_error)?;
        let entries = self.files.entry(plugin.into()).or_default();
        entries.retain(|_, entry| entry.created.elapsed() <= TTL);
        if entries.len() >= 64 || payload.len() > 16 * 1024 * 1024 {
            return Err(CoreError::new(
                "response_limit",
                "Release temporary network responses before requesting more",
            ));
        }
        let mut file = tempfile::tempfile_in(root).map_err(io_error)?;
        file.write_all(payload).map_err(io_error)?;
        entries.insert(
            reference.into(),
            Entry {
                file,
                created: Instant::now(),
                len: payload.len() as u64,
            },
        );
        Ok(())
    }
    pub fn read(
        &mut self,
        plugin: &str,
        reference: &str,
        offset: u64,
        size: usize,
    ) -> Result<(Vec<u8>, bool), CoreError> {
        let entries = self.files.get_mut(plugin).ok_or_else(missing)?;
        let entry = entries.get_mut(reference).ok_or_else(missing)?;
        if entry.created.elapsed() > TTL {
            entries.remove(reference);
            return Err(missing());
        }
        if offset >= entry.len {
            return Ok((Vec::new(), true));
        }
        let count = size.clamp(1, MAX_CHUNK).min((entry.len - offset) as usize);
        let mut data = vec![0; count];
        entry.file.seek(SeekFrom::Start(offset)).map_err(io_error)?;
        entry.file.read_exact(&mut data).map_err(io_error)?;
        Ok((data, offset + count as u64 >= entry.len))
    }
    pub fn release(&mut self, plugin: &str, reference: &str) -> Result<(), CoreError> {
        let entry = self
            .files
            .get_mut(plugin)
            .and_then(|files| files.remove(reference))
            .ok_or_else(missing)?;
        if entry.created.elapsed() > TTL {
            return Err(missing());
        }
        Ok(())
    }
    pub fn remove_plugin(&mut self, plugin: &str) {
        self.files.remove(plugin);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn temporary_reference_is_bound_and_expires() {
        let mut files = TemporaryFiles::default();
        let tmp = tempfile::tempdir().unwrap();
        files.store(tmp.path(), "abc", "ref", b"body").unwrap();
        assert!(files.read("xyz", "ref", 0, 1).is_err());
        assert_eq!(
            files.read("abc", "ref", 1, 2).unwrap(),
            (b"od".to_vec(), false)
        );
        let entry = files.files.get_mut("abc").unwrap().get_mut("ref").unwrap();
        entry.created -= TTL + Duration::from_secs(1);
        assert!(files.read("abc", "ref", 0, 1).is_err());
        assert!(files.release("abc", "ref").is_err());
    }
}
