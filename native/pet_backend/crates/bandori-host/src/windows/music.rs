//! The host owns one level publisher. Pets sample it without frame RPC.
use crate::{
    children::{Child, Kind, Token},
    paths::nonce,
    runtime::Runtime,
};
use anyhow::Result;
use serde_json::json;
use std::{
    path::PathBuf,
    time::{Duration, Instant},
};

#[derive(Default)]
pub(super) struct Service {
    pub(super) current: Option<(Token, PathBuf)>,
    requested_stop: bool,
    failures: u8,
    retry: Option<Instant>,
}

impl Service {
    pub(super) fn reset_failures(&mut self) {
        self.failures = 0;
        self.retry = None;
    }

    fn failed(&mut self, now: Instant) {
        if self.failures < 3 {
            self.retry = Some(now + Duration::from_millis(500 << self.failures));
            self.failures += 1;
        } else {
            self.failures = 4;
            self.retry = None;
            tracing::error!("music service restart limit reached");
        }
    }
}

fn requested(supported: bool, enabled: bool, hidden: bool, active: bool) -> bool {
    supported && enabled && !hidden && active
}

impl Runtime {
    fn music_wanted(&self) -> bool {
        !self.stopping
            && requested(
                cfg!(windows),
                self.config.value["music_bounce_enabled"] == true,
                self.config.value["hide_live2d_model"] == true,
                self.roles.iter().any(|r| {
                    r.music
                        && self
                            .children
                            .all
                            .get(&r.id)
                            .is_some_and(|c| c.ready && c.active())
                }),
            )
    }
    pub(super) fn music_source(&self) -> Result<()> {
        let path = self
            .windows
            .music
            .current
            .as_ref()
            .filter(|(id, _)| {
                self.children
                    .all
                    .get(id)
                    .is_some_and(|c| c.ready && c.active())
            })
            .map(|(_, p)| p);
        self.publish(&format!("NATIVE_MUSIC_SOURCE\t{}", json!({"path":path})))
    }

    fn launch_music(&mut self) -> Result<()> {
        let path = self.install.paths[0].with_file_name(format!("music-{}.shm", nonce()?));
        let mut cmd = self
            .install
            .command(&self.install.executable("bandori-pet-native")?);
        cmd.arg("--music-service").arg(&path);
        let id = self.children.spawn(Kind::Music, cmd)?;
        self.windows.music.requested_stop = false;
        self.windows.music.current = Some((id, path));
        Ok(())
    }

    pub(crate) fn sync_music(&mut self) -> Result<()> {
        if !self.music_wanted() {
            self.windows.music.retry = None;
            if let Some(id) = self.children.find(&Kind::Music) {
                self.windows.music.requested_stop = true;
                self.children.retire(id, Duration::from_millis(1500));
                self.music_source()?;
            }
        } else if self.windows.music.current.is_none()
            && self.windows.music.failures <= 3
            && self.windows.music.retry.is_none()
        {
            if let Err(error) = self.launch_music() {
                self.windows.music.failed(Instant::now());
                tracing::warn!(%error, "music service launch failed");
            }
        }
        Ok(())
    }

    pub(super) fn music_exited(&mut self, id: Token, child: &Child) -> Result<()> {
        if self
            .windows
            .music
            .current
            .as_ref()
            .is_none_or(|(token, _)| *token != id)
        {
            return Ok(());
        }
        if let Some((_, path)) = self.windows.music.current.take() {
            if path.is_file() {
                if let Err(error) = pet_ipc::level::cleanup(&path) {
                    if path.is_file() {
                        tracing::warn!(%error, "music mapping cleanup deferred until last reader exits");
                    }
                }
            }
        }
        if self.stopping {
            return Ok(());
        }
        if !self.windows.music.requested_stop && self.music_wanted() {
            if child.started.elapsed() > Duration::from_secs(60) {
                self.windows.music.reset_failures();
            }
            self.windows.music.failed(Instant::now());
            self.music_source()?;
        }
        self.sync_music()
    }

    pub(super) fn check_music(&mut self) -> Result<()> {
        if self
            .windows
            .music
            .retry
            .is_some_and(|when| Instant::now() >= when)
        {
            self.windows.music.retry = None;
            self.sync_music()?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unsupported_inactive_and_hidden_do_not_request_service() {
        for (platform, enabled, hidden, active) in [
            (false, true, false, true),
            (true, false, false, true),
            (true, true, true, true),
            (true, true, false, false),
        ] {
            assert!(!requested(platform, enabled, hidden, active));
        }
        assert!(requested(true, true, false, true));
    }

    #[test]
    fn recovery_is_bounded_and_exponential() {
        let mut state = Service::default();
        let now = Instant::now();
        for delay in [500, 1000, 2000] {
            state.failed(now);
            assert_eq!(state.retry, Some(now + Duration::from_millis(delay)));
        }
        state.failed(now);
        assert!(state.retry.is_none());
        state.reset_failures();
        assert_eq!(state.failures, 0);
    }
}
