#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]
mod api;
mod children;
mod config;
mod logging;
mod models;
mod paths;
mod plugin_chat;
mod plugins;
mod runtime;
mod services;
mod settings;
mod windows;

fn main() -> anyhow::Result<()> {
    #[cfg(windows)]
    pet_process::windows::isolate_standard_handles()?;
    if std::env::args_os()
        .nth(1)
        .is_some_and(|v| v == "--test-speech")
    {
        return api::speech::offline();
    }
    pet_platform::initialize();
    let Some(install) = paths::Install::discover()? else {
        return Ok(());
    };
    logging::initialize(&install.data, install.debug);
    #[cfg(target_os = "macos")]
    return pet_platform::tray::on_main_thread(move || start(install))?;
    #[cfg(not(target_os = "macos"))]
    start(install)
}

fn start(install: paths::Install) -> anyhow::Result<()> {
    let pool = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?;
    let restart_args = install.restart_args();
    let outcome = pool.block_on(runtime::run(install));
    pool.shutdown_timeout(std::time::Duration::from_secs(2));
    let restart = outcome.inspect_err(|error| tracing::error!(%error,"runtime failed"))?;
    tracing::info!(restart, "runtime stopped");
    if restart {
        use std::process::{Command, Stdio};
        Command::new(std::env::current_exe()?)
            .args(restart_args)
            .env_remove("BANDORI_PET_IPC_SERVER_NAME")
            .env_remove("BANDORI_PET_RESTARTED_FROM_CHILD")
            .env_remove("BANDORI_PET_MAIN_PID")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
    }
    Ok(())
}
