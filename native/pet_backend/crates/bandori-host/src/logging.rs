//! Operational diagnostics. Payloads, settings values, chat content and
//! private pipe frames never go to the log, including in debug mode.
use std::{
    fs::{self, File},
    io,
    path::Path,
};
use tracing_subscriber::{fmt::writer::MakeWriterExt, EnvFilter};

fn file(root: &Path) -> io::Result<File> {
    let path = root.join(".runtime/host.log");
    if path.is_symlink() {
        return Err(io::Error::other("invalid log path"));
    }
    if path.metadata().is_ok_and(|m| m.len() >= 4 * 1024 * 1024) {
        let old = root.join(".runtime/host.previous.log");
        fs::rename(&path, old)?;
    }
    let mut open = File::options();
    open.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        open.mode(0o600);
    }
    open.open(path)
}

pub fn initialize(root: &Path, debug: bool) {
    let default = if debug {
        "warn,BandoriPet=debug,pet_platform=debug,pet_ipc=info"
    } else {
        "warn,BandoriPet=info"
    };
    let builder = tracing_subscriber::fmt()
        .with_env_filter(EnvFilter::try_from_default_env().unwrap_or_else(|_| default.into()))
        .with_ansi(false);
    match file(root) {
        Ok(log) => builder.with_writer(log.and(io::stderr)).init(),
        Err(e) => {
            builder.with_writer(io::stderr).init();
            tracing::error!(%e,"host log unavailable");
        }
    }
    tracing::info!(
        version = env!("CARGO_PKG_VERSION"),
        pid = std::process::id(),
        "runtime starting"
    );
}
#[cfg(test)]
mod tests {
    #[test]
    fn rotates_previous_log_only() -> std::io::Result<()> {
        use std::{fs, io::Write};
        let dir = tempfile::tempdir()?;
        let root = dir.path();
        fs::create_dir(root.join(".runtime"))?;
        fs::File::create(root.join(".runtime/host.log"))?.set_len(4 * 1024 * 1024)?;
        writeln!(super::file(root)?, "started")?;
        assert_eq!(
            fs::metadata(root.join(".runtime/host.previous.log"))?.len(),
            4 * 1024 * 1024
        );
        assert_eq!(
            fs::read_to_string(root.join(".runtime/host.log"))?,
            "started\n"
        );
        Ok(())
    }
}
