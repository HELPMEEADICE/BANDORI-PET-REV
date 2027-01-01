//! Each token identifies one supervised process generation, never a reusable OS PID.
use std::collections::{hash_map::Entry, HashMap};

#[derive(Debug, PartialEq)]
enum Stage {
    Running,
    Retiring,
    Killing,
    Reaping,
}

#[derive(Default)]
pub struct Lifecycle {
    children: HashMap<usize, Stage>,
    shutdown: bool,
    forced: bool,
    drained: bool,
}

impl Lifecycle {
    pub fn register(&mut self, token: usize) -> bool {
        if self.shutdown {
            return false;
        }
        match self.children.entry(token) {
            Entry::Vacant(e) => {
                e.insert(Stage::Running);
                true
            }
            Entry::Occupied(_) => false,
        }
    }

    pub fn retire(&mut self, token: usize) -> bool {
        if let Some(stage @ Stage::Running) = self.children.get_mut(&token) {
            *stage = Stage::Retiring;
            return true;
        }
        false
    }

    pub fn escalate(&mut self, token: usize) -> bool {
        if let Some(stage @ Stage::Retiring) = self.children.get_mut(&token) {
            *stage = Stage::Killing;
            self.forced |= self.shutdown;
            return true;
        }
        false
    }

    // Keep ownership through final output callbacks, including reentrant exit notifications.
    pub fn begin_reap(&mut self, token: usize) -> bool {
        match self.children.get_mut(&token) {
            None | Some(Stage::Reaping) => false,
            Some(stage) => {
                *stage = Stage::Reaping;
                true
            }
        }
    }

    pub fn release(&mut self, token: usize) {
        if matches!(self.children.get(&token), Some(Stage::Reaping)) {
            self.children.remove(&token);
        }
    }

    pub fn shutdown(&mut self) -> bool {
        !std::mem::replace(&mut self.shutdown, true)
    }

    pub fn drain(&mut self, workers_busy: bool) -> bool {
        self.shutdown
            && self.children.is_empty()
            && !workers_busy
            && !std::mem::replace(&mut self.drained, true)
    }

    pub fn forced(&self) -> bool {
        self.forced
    }
}

#[cfg(windows)]
pub mod windows {
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use std::{io, os::windows::io::RawHandle, ptr::null};
    use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    use windows_sys::Win32::System::Threading::{
        OpenProcess, WaitForSingleObject, INFINITE, PROCESS_SYNCHRONIZE,
    };

    /// A parent can pass inheritable standard handles to a GUI executable.
    /// Redirecting a later child's stdio does not itself revoke those copies.
    /// Call at process entry, before creating any threads or children.
    pub fn isolate_standard_handles() -> io::Result<()> {
        use windows_sys::Win32::Foundation::{
            GetHandleInformation, SetHandleInformation, HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE,
        };

        for handle in [
            io::stdin().as_raw_handle(),
            io::stdout().as_raw_handle(),
            io::stderr().as_raw_handle(),
        ] {
            if handle.is_null() || handle == INVALID_HANDLE_VALUE {
                continue;
            }
            let mut flags = 0;
            // SAFETY: these are borrowed standard handles, never closed here.
            // Some GUI launches have no console or a stale console handle.
            if unsafe { GetHandleInformation(handle, &mut flags) } != 0
                && flags & HANDLE_FLAG_INHERIT != 0
                // SAFETY: only change the inheritance bit on our own handle.
                && unsafe { SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0) } == 0
            {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(())
    }

    pub fn open(pid: u32) -> std::io::Result<OwnedHandle> {
        // SAFETY: OpenProcess returns a fresh handle owned by this caller or null.
        let raw = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) };
        if raw.is_null() {
            return Err(std::io::Error::last_os_error());
        }
        Ok(unsafe { OwnedHandle::from_raw_handle(raw) })
    }

    pub fn wait(handle: &OwnedHandle) -> bool {
        // SAFETY: handle remains borrowed until the wait completes.
        unsafe { WaitForSingleObject(handle.as_raw_handle(), INFINITE) == WAIT_OBJECT_0 }
    }

    pub fn exited(handle: &OwnedHandle) -> bool {
        // SAFETY: handle is a borrowed SYNCHRONIZE handle from open().
        unsafe { WaitForSingleObject(handle.as_raw_handle(), 0) == WAIT_OBJECT_0 }
    }

    /// An unnamed, non-inheritable job. Closing its last handle terminates the
    /// remaining descendants, including interpreter redirectors and workers.
    #[derive(Debug)]
    pub struct Job {
        owner: OwnedHandle,
    }

    impl Job {
        /// Stop remaining descendants while keeping the job open for accounting.
        pub fn terminate(&self) -> io::Result<()> {
            use windows_sys::Win32::System::JobObjects::TerminateJobObject;
            // SAFETY: this job handle is owned for the duration of the call.
            if unsafe { TerminateJobObject(self.owner.as_raw_handle(), 1) } == 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        }

        /// Keep synchronization handles across termination. Job accounting
        /// can reach zero before a terminating interpreter is signalled.
        pub fn members(&self) -> io::Result<Vec<OwnedHandle>> {
            use windows_sys::Win32::System::JobObjects::{
                JobObjectBasicProcessIdList, QueryInformationJobObject,
            };
            #[repr(C)]
            struct Members {
                assigned: u32,
                count: u32,
                ids: [usize; 256],
            }
            let mut info = Members {
                assigned: 0,
                count: 0,
                ids: [0; 256],
            };
            // SAFETY: Members is the variable-length JOBOBJECT_BASIC_PROCESS_ID_LIST
            // with space for 256 IDs. The kernel receives the full buffer size.
            if unsafe {
                QueryInformationJobObject(
                    self.owner.as_raw_handle(),
                    JobObjectBasicProcessIdList,
                    std::ptr::from_mut(&mut info).cast(),
                    std::mem::size_of_val(&info) as u32,
                    std::ptr::null_mut(),
                )
            } == 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(info
                .ids
                .iter()
                .take(info.count as usize)
                .filter_map(|&pid| open(u32::try_from(pid).ok()?).ok())
                .collect())
        }

        /// # Safety
        /// `process` must be a live process handle owned by the caller for
        /// this entire call, with PROCESS_SET_QUOTA and PROCESS_TERMINATE.
        pub unsafe fn attach(process: RawHandle) -> io::Result<Self> {
            // SAFETY: forward the unchanged handle within its borrow.
            unsafe { Self::attach_with_limits(process, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE) }
        }

        /// The trusted settings executable can explicitly start the approved
        /// installer after shutdown. Other descendants still inherit the job.
        ///
        /// # Safety
        /// As for attach, with a handle to our own trusted settings program.
        /// This must never be used for a plugin or an inference worker.
        pub unsafe fn attach_settings(process: RawHandle) -> io::Result<Self> {
            // SAFETY: forward the unchanged handle within its borrow.
            unsafe {
                Self::attach_with_limits(
                    process,
                    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK,
                )
            }
        }

        unsafe fn attach_with_limits(process: RawHandle, flags: u32) -> io::Result<Self> {
            // SAFETY: null attributes and name create a new private job.
            let raw = unsafe { CreateJobObjectW(null(), null()) };
            if raw.is_null() {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: CreateJobObjectW transferred one new handle to us.
            let owner = unsafe { OwnedHandle::from_raw_handle(raw) };
            let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            limits.BasicLimitInformation.LimitFlags = flags;
            // SAFETY: the limits pointer and length match the information
            // class. Both handles remain live until assignment returns.
            unsafe {
                if SetInformationJobObject(
                    raw,
                    JobObjectExtendedLimitInformation,
                    std::ptr::from_ref(&limits).cast(),
                    std::mem::size_of_val(&limits) as u32,
                ) == 0
                    || AssignProcessToJobObject(raw, process) == 0
                {
                    return Err(io::Error::last_os_error());
                }
            }
            Ok(Self { owner })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stale_timers_and_reentrant_receipts_are_ignored() {
        let mut l = Lifecycle::default();
        assert!(l.register(1));
        assert!(l.retire(1));
        assert!(!l.register(1));
        assert!(l.register(2));
        assert!(!l.escalate(2));
        assert!(l.begin_reap(1));
        assert!(!l.begin_reap(1));
        assert!(!l.escalate(1));
        l.release(1);
        assert!(!l.escalate(1));
        assert!(l.retire(2));
    }

    #[test]
    fn shutdown_drains_once_after_receipt_and_workers() {
        let mut l = Lifecycle::default();
        assert!(l.register(1));
        assert!(l.shutdown());
        assert!(!l.shutdown());
        assert!(!l.register(2));
        assert!(l.retire(1));
        assert!(l.escalate(1));
        assert!(l.forced());
        assert!(l.begin_reap(1));
        assert!(!l.drain(false));
        l.release(1);
        assert!(!l.drain(true));
        assert!(l.drain(false));
        assert!(!l.drain(false));
    }
}
