//! The reliable position message can be the last frame before process exit.
//! Retry after releasing the config lock, including during shutdown.
use super::{Role, Runtime, Token};
use anyhow::{ensure, Result};
use serde_json::Value;
use std::{collections::HashMap, io, time::Duration};
use tokio::time::Instant;

// At most two coordinate systems per peer. The IPC router admits 512 peers.
const CAPACITY: usize = 1024;
const DEADLINE: Duration = Duration::from_secs(2);

pub(super) struct Update {
    id: Token,
    character: String,
    costume: String,
    pixel: bool,
    data: Value,
    deadline: Instant,
}

impl Update {
    pub(super) fn new(role: &Role, data: Value) -> Result<Self> {
        ensure!(data.is_object(), "invalid placement");
        Ok(Self {
            id: role.id,
            character: role.model.character.clone(),
            costume: role.model.costume.clone(),
            pixel: data["pet_mode"].as_str().unwrap_or(&role.mode) == "pixel",
            data,
            deadline: Instant::now() + DEADLINE,
        })
    }
}

#[derive(Default)]
pub(super) struct Pending {
    updates: HashMap<(Token, bool), Update>,
    retry_at: Option<Instant>,
    pub(super) failed_at_exit: bool,
}

impl Pending {
    pub(super) fn waiting(&self) -> bool {
        !self.updates.is_empty()
    }

    pub(super) fn next(&self) -> Instant {
        self.retry_at.unwrap_or_else(Instant::now)
    }

    pub(super) fn retire(&mut self, id: Token) {
        self.updates.remove(&(id, false));
        self.updates.remove(&(id, true));
    }
}

fn retryable(error: &anyhow::Error) -> bool {
    error
        .downcast_ref::<io::Error>()
        .is_some_and(|e| e.kind() == io::ErrorKind::WouldBlock)
        || matches!(
            error.downcast_ref::<pet_config::ConfigError>(),
            Some(pet_config::ConfigError::Replace { .. })
        )
        || error.to_string() == "configuration conflict"
}

impl Runtime {
    fn persist_placement(&mut self, update: &Update) -> Result<()> {
        // An editor may have changed other fields or the selected costume
        // while the queue was waiting. Rebase only on the same generation.
        if self.config.changed() {
            let changes = self.config.reload()?;
            if !self.stopping && changes.as_object().is_some_and(|m| !m.is_empty()) {
                self.committed(changes, false, "")?;
            }
        }
        if self
            .roles
            .iter()
            .any(|role| role.model.character == update.character && role.id != update.id)
        {
            return Ok(());
        }
        let delta =
            self.config
                .placement(&update.character, &update.costume, update.data.clone())?;
        if !self.stopping && delta.as_object().is_some_and(|m| !m.is_empty()) {
            self.committed(delta, false, "")?;
        }
        Ok(())
    }

    pub(super) fn record_placement(&mut self, update: Update) -> Result<()> {
        let key = (update.id, update.pixel);
        self.positions.updates.remove(&key);
        if let Err(error) = self.persist_placement(&update) {
            if !retryable(&error)
                || Instant::now() >= update.deadline
                || self.positions.updates.len() >= CAPACITY
            {
                self.positions.failed_at_exit |= self.stopping;
                return Err(error);
            }
            self.positions.updates.insert(key, update);
            self.positions
                .retry_at
                .get_or_insert_with(|| Instant::now() + Duration::from_millis(30));
        }
        Ok(())
    }

    pub(super) fn retry_placements(&mut self) {
        self.positions.retry_at = None;
        for (_, update) in std::mem::take(&mut self.positions.updates) {
            if let Err(error) = self.record_placement(update) {
                tracing::error!(%error,"unable to save pet position");
            }
        }
    }
}
