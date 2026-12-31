//! Keep the runtime identity for the lifetime of this renderer.
//! The first renderer is the sole fallback candidate in a legacy launch.

use std::io;
use std::time::Duration;

const RESTART_MARKER: &str = "BANDORI_PET_RESTARTED_FROM_CHILD";
const RESTART_COOLDOWN: Duration = Duration::from_secs(60);

pub struct Owner {
    #[cfg(windows)]
    process: std::os::windows::io::OwnedHandle,
    #[cfg(unix)]
    pid: libc::pid_t,
    #[cfg(unix)]
    direct: bool,
}

impl Owner {
    pub fn watch(pid: u32) -> io::Result<Option<Self>> {
        if pid == 0 {
            return Ok(None);
        }
        if pid == std::process::id() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "cannot supervise self",
            ));
        }
        #[cfg(windows)]
        {
            let process = pet_process::windows::open(pid)?;
            Ok(Some(Self { process }))
        }
        #[cfg(unix)]
        {
            let pid = libc::pid_t::try_from(pid)
                .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
            // SAFETY: getppid takes no arguments.
            let direct = unsafe { libc::getppid() } == pid;
            Ok(Some(Self { pid, direct }))
        }
    }

    #[cfg(windows)]
    pub fn exited(&self) -> io::Result<bool> {
        use std::os::windows::io::AsRawHandle;
        use windows::Win32::Foundation::{HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT};
        use windows::Win32::System::Threading::WaitForSingleObject;
        // SAFETY: the owned process remains alive during this nonblocking wait.
        // Unlike GetExitCodeProcess, the signalled state distinguishes exit 259
        // from STILL_ACTIVE and keeps observing the same process after PID reuse.
        match unsafe { WaitForSingleObject(HANDLE(self.process.as_raw_handle()), 0) } {
            WAIT_TIMEOUT => Ok(false),
            WAIT_OBJECT_0 => Ok(true),
            _ => Err(io::Error::last_os_error()),
        }
    }

    #[cfg(unix)]
    pub fn exited(&self) -> io::Result<bool> {
        if self.direct {
            // SAFETY: getppid takes no arguments. Reparenting indicates that
            // the original owner exited, even if its PID is recycled.
            return Ok(unsafe { libc::getppid() } != self.pid);
        }
        // A launcher may supply a supervising grandparent. Signal zero only
        // checks existence. The positive PID was checked in watch().
        // SAFETY: kill with zero never delivers a signal.
        if unsafe { libc::kill(self.pid, 0) } == 0 {
            return Ok(false);
        }
        let error = io::Error::last_os_error();
        match error.raw_os_error() {
            Some(libc::ESRCH) => Ok(true),
            Some(libc::EPERM) => Ok(false),
            _ => Err(error),
        }
    }
}

fn may_restart(index: usize, recovered: bool, uptime: Duration) -> bool {
    index == 0 && (!recovered || uptime >= RESTART_COOLDOWN)
}

pub fn recover(args: &super::Args, uptime: Duration) -> io::Result<()> {
    let Some((program, arguments)) = &args.restart else {
        return Ok(());
    };
    let recovered = std::env::var_os(RESTART_MARKER).as_deref() == Some("1".as_ref());
    if !may_restart(args.index, recovered, uptime) {
        if args.index == 0 {
            eprintln!("native owner exited again within one minute, suppressing restart");
        }
        return Ok(());
    }
    let mut command = std::process::Command::new(program);
    command
        .args(arguments)
        .env_remove("BANDORI_PET_IPC_SERVER_NAME")
        .env(RESTART_MARKER, "1")
        .current_dir(&args.assets_root)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    // The replacement takes over independently after the renderer exits.
    command.spawn().map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_renderer_only_recovers_once_per_minute() {
        assert!(!may_restart(1, false, Duration::from_secs(500)));
        assert!(may_restart(0, false, Duration::ZERO));
        assert!(!may_restart(0, true, Duration::from_millis(59_999)));
        assert!(may_restart(0, true, Duration::from_secs(60)));
    }

    #[test]
    fn detached_and_invalid_watchers_are_distinct() {
        assert!(Owner::watch(0).unwrap().is_none());
        assert!(Owner::watch(std::process::id()).is_err());
        #[cfg(unix)]
        assert!(Owner::watch(u32::MAX).is_err());
    }
}
