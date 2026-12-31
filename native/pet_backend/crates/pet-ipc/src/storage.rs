//! Stable lifetime locks are separate from the legacy data-file transaction lock.
use std::fs::{File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use fs2::FileExt;
use memmap2::MmapMut;

use crate::protocol::{Header, MAX_MAPPING_SIZE};
use crate::{Error, Result};

pub(crate) fn sidecar(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_os_string();
    name.push(suffix);
    PathBuf::from(name)
}

pub(crate) fn open(path: &Path, create: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options
        .read(true)
        .write(true)
        .create(create)
        .truncate(false);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path)
}

pub(crate) struct Lock<'a>(&'a File);

fn try_exclusive(file: &File) -> Result<()> {
    FileExt::try_lock_exclusive(file).map_err(|error| {
        if error.kind() == io::ErrorKind::WouldBlock
            || error.raw_os_error() == fs2::lock_contended_error().raw_os_error()
        {
            Error::InUse
        } else {
            Error::Io(error)
        }
    })
}

// A pipe can reach EOF while the exiting peer still holds file locks.
// Only disconnected peers use a bounded grace period; normal close stays nonblocking.
fn try_exclusive_until(file: &File, deadline: Option<Instant>) -> Result<()> {
    loop {
        match try_exclusive(file) {
            Err(Error::InUse) if deadline.is_some_and(|until| Instant::now() < until) => {
                std::thread::sleep(Duration::from_millis(5));
            }
            result => return result,
        }
    }
}

impl<'a> Lock<'a> {
    pub fn try_shared(file: &'a File) -> Result<Self> {
        FileExt::try_lock_shared(file).map_err(|error| {
            if error.kind() == io::ErrorKind::WouldBlock
                || error.raw_os_error() == fs2::lock_contended_error().raw_os_error()
            {
                Error::InUse
            } else {
                Error::Io(error)
            }
        })?;
        Ok(Self(file))
    }

    pub fn try_exclusive(file: &'a File) -> Result<Self> {
        try_exclusive(file)?;
        Ok(Self(file))
    }

    pub fn exclusive(file: &'a File) -> io::Result<Self> {
        FileExt::lock_exclusive(file)?;
        Ok(Self(file))
    }
}

impl Drop for Lock<'_> {
    fn drop(&mut self) {
        // Closing the handle is the final OS-level fallback if unlocking fails.
        if let Err(error) = FileExt::unlock(self.0) {
            eprintln!("pet-ipc: data unlock failed: {error}");
        }
    }
}

pub(crate) struct Storage {
    pub map: Option<MmapMut>,
    pub file: Option<File>,
    lease: Option<File>,
    owner: Option<File>,
    path: PathBuf,
}

impl Storage {
    pub fn create(path: &Path, header: Header, size: usize, temporary: bool) -> Result<Self> {
        Self::create_inner(path, size, Some(header), temporary)
    }

    pub fn create_region(path: &Path, size: usize, header: Option<Header>) -> Result<Self> {
        Self::create_inner(path, size, header, false)
    }

    fn create_inner(
        path: &Path,
        size: usize,
        header: Option<Header>,
        temporary: bool,
    ) -> Result<Self> {
        if !(1..=MAX_MAPPING_SIZE).contains(&size) {
            return Err(Error::InvalidExtent);
        }
        let owner = open(&sidecar(path, ".owner"), true)?;
        try_exclusive(&owner)?;
        let lease = open(&sidecar(path, ".lease"), true)?;
        // Never truncate a crashed owner's queue while survivors still map it.
        try_exclusive(&lease)?;
        let file = if temporary {
            let mut options = OpenOptions::new();
            options.read(true).write(true).create_new(true);
            #[cfg(windows)]
            {
                use std::os::windows::fs::OpenOptionsExt;
                const FILE_FLAG_DELETE_ON_CLOSE: u32 = 0x0400_0000;
                options.custom_flags(FILE_FLAG_DELETE_ON_CLOSE);
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            options.open(path)?
        } else {
            open(path, true)?
        };
        let map = {
            let _lock = Lock::exclusive(&file)?;
            if header.is_some() {
                // Discard bytes left by a crashed owner before opening a new ring.
                file.set_len(0)?;
            }
            file.set_len(size as u64)?;
            // SAFETY: exclusive lease prevents resize/removal by every pet-ipc
            // participant. Data access is serialized by the legacy file lock.
            let mut map = unsafe { MmapMut::map_mut(&file)? };
            if let Some(header) = header {
                // Only the header is read until a publisher commits a slot.
                // Leave the unused payload pages untouched.
                header.encode(&mut map);
            } else {
                // Raw regions can be read in full before any writes.
                map.fill(0);
            }
            map
        };
        // Keep the owner locked during the exclusive -> shared transition.
        FileExt::unlock(&lease)?;
        FileExt::lock_shared(&lease)?;
        Ok(Self {
            map: Some(map),
            file: Some(file),
            lease: Some(lease),
            owner: Some(owner),
            path: path.into(),
        })
    }

    pub fn attach(path: &Path) -> Result<Self> {
        Self::attach_region(path, true)
    }

    pub fn attach_region(path: &Path, validate: bool) -> Result<Self> {
        Self::attach_region_impl(path, validate, false)
    }

    pub fn try_attach_region(path: &Path) -> Result<Self> {
        Self::attach_region_impl(path, false, true)
    }

    fn attach_region_impl(path: &Path, validate: bool, nonblocking: bool) -> Result<Self> {
        let lease = open(&sidecar(path, ".lease"), true)?;
        if nonblocking {
            FileExt::try_lock_shared(&lease)?;
        } else {
            FileExt::lock_shared(&lease)?;
        }
        let file = open(path, false)?;
        let map = {
            let _lock = if nonblocking {
                Lock::try_exclusive(&file)?
            } else {
                Lock::exclusive(&file)?
            };
            let length = file.metadata()?.len();
            if !(1..=MAX_MAPPING_SIZE as u64).contains(&length) {
                return Err(Error::InvalidExtent);
            }
            // SAFETY: see create(); retain the shared lease until after unmap.
            let map = unsafe { MmapMut::map_mut(&file)? };
            if validate {
                Header::decode(&map)?;
            }
            map
        };
        Ok(Self {
            map: Some(map),
            file: Some(file),
            lease: Some(lease),
            owner: None,
            path: path.into(),
        })
    }

    pub fn close(&mut self) -> Result<()> {
        self.close_with_deadline(None)
    }

    pub fn close_after_disconnect(&mut self) -> Result<()> {
        self.close_with_deadline(Some(Instant::now() + Duration::from_secs(1)))
    }

    fn close_with_deadline(&mut self, deadline: Option<Instant>) -> Result<()> {
        if self.map.take().is_none() {
            return Ok(());
        }
        // Windows requires unmap and file close before unlink. Keep the lease
        // until both are finished, then acquire owner -> exclusive lease.
        self.file.take();
        let mut shared_lease = self.lease.take();
        if deadline.is_none() {
            shared_lease.take();
        }
        // During disconnect recovery retain our old generation's shared lease
        // until owner acquisition. A new owner cannot recreate its data while
        // we wait for the crashed owner's OS-level lock release.
        let owner = match self.owner.take() {
            Some(owner) => owner,
            None => {
                let candidate = open(&sidecar(&self.path, ".owner"), true)?;
                match try_exclusive_until(&candidate, deadline) {
                    Ok(()) => {}
                    Err(Error::InUse) => return Ok(()),
                    Err(error) => return Err(error),
                }
                candidate
            }
        };
        drop(shared_lease);
        let lease = open(&sidecar(&self.path, ".lease"), true)?;
        match try_exclusive_until(&lease, deadline) {
            Ok(()) => match std::fs::remove_file(&self.path) {
                Ok(()) => {
                    // Last survivor of a crashed router. The exclusive owner
                    // and lease locks prevent racing a new generation's FIFO.
                    #[cfg(unix)]
                    crate::wake::Wake::cleanup(&self.path);
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                Err(e) => return Err(e.into()),
            },
            Err(Error::InUse) => {}
            Err(error) => return Err(error),
        }
        drop(owner);
        // Never unlink sidecars: doing so splits the lock namespace on Unix.
        Ok(())
    }
}

impl Drop for Storage {
    fn drop(&mut self) {
        if let Err(error) = self.close() {
            eprintln!("pet-ipc: storage cleanup failed: {error}");
        }
    }
}
