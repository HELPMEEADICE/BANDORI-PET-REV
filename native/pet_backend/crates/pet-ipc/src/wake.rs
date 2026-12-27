//! Edge hints only. The mapped cursors remain authoritative even if a hint
//! coalesces, a producer dies between commit and signal, or an old peer writes.
//! Only the two router inputs have listeners. No payload is sent here.
pub(crate) use platform::Wake;

#[cfg(windows)]
mod platform {
    use std::hash::{DefaultHasher, Hash, Hasher};
    use std::io;
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use std::path::Path;
    use windows_sys::Win32::System::Threading::{
        CreateEventW, OpenEventW, SetEvent, WaitForMultipleObjects, EVENT_MODIFY_STATE,
    };

    pub(crate) struct Wake(OwnedHandle);

    fn name(path: &Path) -> Vec<u16> {
        let mut hash = DefaultHasher::new();
        path.hash(&mut hash);
        format!("Local\\BDIPC01-{:016x}\0", hash.finish())
            .encode_utf16()
            .collect()
    }

    impl Wake {
        pub fn listen(path: &Path) -> io::Result<Self> {
            // SAFETY: NUL-terminated name, default security, non-inheritable
            // auto-reset event. Each successful call returns a new handle.
            let handle = unsafe { CreateEventW(std::ptr::null(), 0, 0, name(path).as_ptr()) };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self(unsafe { OwnedHandle::from_raw_handle(handle) }))
        }

        pub fn connect(path: &Path) -> Option<Self> {
            // SAFETY: same name contract, producers only need SetEvent.
            let handle = unsafe { OpenEventW(EVENT_MODIFY_STATE, 0, name(path).as_ptr()) };
            (!handle.is_null()).then(|| Self(unsafe { OwnedHandle::from_raw_handle(handle) }))
        }

        pub fn signal(&self) {
            // SAFETY: self owns a live event handle.
            unsafe {
                SetEvent(self.0.as_raw_handle());
            }
        }

        pub fn wait(pair: &[Self; 2], ms: u32) {
            let handles = pair.each_ref().map(|w| w.0.as_raw_handle());
            // SAFETY: both handles remain live throughout the bounded wait.
            unsafe {
                WaitForMultipleObjects(2, handles.as_ptr(), 0, ms);
            }
        }
    }
}

#[cfg(unix)]
mod platform {
    use crate::storage::sidecar;
    use std::ffi::CString;
    use std::fs::{File, OpenOptions};
    use std::io::{self, Read, Write};
    use std::os::fd::AsRawFd;
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
    use std::path::{Path, PathBuf};

    pub(crate) struct Wake(File, Option<PathBuf>);

    fn open(path: &Path) -> io::Result<File> {
        // RDWR keeps a reader alive through concurrent shutdown (no SIGPIPE).
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
            .open(path)?;
        let metadata = file.metadata()?;
        // SAFETY: geteuid has no pointer arguments or preconditions.
        if !metadata.file_type().is_fifo()
            || metadata.mode() & 0o077 != 0
            || metadata.uid() != unsafe { libc::geteuid() }
        {
            return Err(io::Error::other("invalid IPC wake FIFO"));
        }
        Ok(file)
    }

    impl Wake {
        pub fn cleanup(path: &Path) {
            let fifo = sidecar(path, ".wake");
            if std::fs::symlink_metadata(&fifo).is_ok_and(|m| m.file_type().is_fifo()) {
                let _ = std::fs::remove_file(fifo);
            }
        }

        pub fn listen(path: &Path) -> io::Result<Self> {
            let path = sidecar(path, ".wake");
            let name = CString::new(path.as_os_str().as_bytes())?;
            // SAFETY: name is NUL terminated. Only the queue owner creates
            // this FIFO; reuse the empty inode left by a killed owner.
            if unsafe { libc::mkfifo(name.as_ptr(), 0o600) } != 0 {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::AlreadyExists {
                    return Err(error);
                }
            }
            Ok(Self(open(&path)?, Some(path)))
        }

        pub fn connect(path: &Path) -> Option<Self> {
            open(&sidecar(path, ".wake")).ok().map(|f| Self(f, None))
        }

        pub fn signal(&self) {
            // EAGAIN means a wake is already pending.
            let _ = (&self.0).write(&[1]);
        }

        pub fn wait(pair: &[Self; 2], ms: u32) {
            let mut fds = pair.each_ref().map(|w| libc::pollfd {
                fd: w.0.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
            // SAFETY: both descriptors and the writable array stay live.
            if unsafe { libc::poll(fds.as_mut_ptr(), 2, ms as i32) } > 0 {
                for (fd, wake) in fds.iter().zip(pair) {
                    if fd.revents & libc::POLLIN != 0 {
                        let _ = (&wake.0).read(&mut [0; 4096]);
                    }
                }
            }
        }
    }

    impl Drop for Wake {
        fn drop(&mut self) {
            if let Some(path) = self.1.take() {
                let _ = std::fs::remove_file(path);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Wake;
    use crate::Queue;
    use std::time::Instant;

    #[test]
    fn notify_after_commit_on_both_lanes() -> Result<(), Box<dyn std::error::Error>> {
        let dir = tempfile::tempdir()?;
        let paths = [dir.path().join("a"), dir.path().join("b")];
        let mut owners = [
            Queue::create(&paths[0], 4, 64)?,
            Queue::create(&paths[1], 4, 64)?,
        ];
        let wakes = [Wake::listen(&paths[0])?, Wake::listen(&paths[1])?];
        for (path, owner) in paths.iter().zip(&mut owners) {
            let mut writer = Queue::attach(path, true)?;
            writer.publish("ready")?;
            let start = Instant::now();
            Wake::wait(&wakes, 2000);
            assert!(start.elapsed().as_millis() < 1500);
            assert_eq!(owner.read()?, ["ready"]);
        }
        drop(wakes);
        assert!(Wake::connect(&paths[0]).is_none());
        Ok(())
    }
}
