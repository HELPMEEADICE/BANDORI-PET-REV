use crate::{valid, Error};
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};

/// Per-connection response ownership. The transport wakes its own event loop;
/// deadlines are checked again here even when a nested handler delays the timer.
#[derive(Default)]
pub struct PendingRequests {
    calls: HashMap<String, Instant>,
    closed: bool,
}

impl PendingRequests {
    pub fn begin(&mut self, id: &str, timeout_ms: u64) -> Result<(), Error> {
        if self.closed {
            return Err(Error::Disconnected);
        }
        if !valid(id, 128) {
            return Err(Error::Id);
        }
        if timeout_ms == 0 {
            return Err(Error::InvalidTimeout);
        }
        if self.calls.contains_key(id) {
            return Err(Error::Duplicate);
        }
        if self.calls.len() >= 1024 {
            return Err(Error::Busy);
        }
        let end = Instant::now()
            .checked_add(Duration::from_millis(timeout_ms))
            .ok_or(Error::InvalidTimeout)?;
        self.calls.insert(id.to_owned(), end);
        Ok(())
    }

    /// Take a response exactly once. Late, cancelled or unrelated IDs do not
    /// complete any other call on the connection.
    pub fn complete(&mut self, id: &str) -> Result<bool, Error> {
        match self.calls.remove(id) {
            Some(end) if Instant::now() >= end => Err(Error::Timeout),
            Some(_) => Ok(true),
            None => Ok(false),
        }
    }

    pub fn cancel(&mut self, id: &str) -> bool {
        self.calls.remove(id).is_some()
    }

    pub fn disconnect(&mut self) -> Vec<String> {
        self.closed = true;
        self.calls.drain().map(|(key, _)| key).collect()
    }
}
