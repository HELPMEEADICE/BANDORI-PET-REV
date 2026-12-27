//! A stopped consumer can hold an OS transaction lock. Never block the
//! session on that handle. Only allocate a retry entry on actual contention.
use super::Stats;
use crate::message::{split, PetUpdate};
use crate::{Error, Queue, Result};
use std::collections::VecDeque;
use std::time::{Duration, Instant};

#[derive(PartialEq)]
enum Stream {
    Pose(String),
    Position(String),
    Drag(String, String),
}

struct Deferred {
    raw: String,
    stream: Option<Stream>,
    queued: Instant,
}

pub(super) struct Lane {
    queue: Queue,
    backlog: VecDeque<Deferred>,
}

impl Lane {
    pub fn new(queue: Queue) -> Self {
        Self {
            queue,
            backlog: VecDeque::new(),
        }
    }

    pub fn pending(&self) -> bool {
        !self.backlog.is_empty()
    }

    // The reliable end/offline may pass a blocked transient lane. Do not
    // reintroduce the old instance or an earlier cumulative drag afterwards.
    pub fn forget(&mut self, sender: &str, drag: Option<&str>) -> u64 {
        let before = self.backlog.len();
        self.backlog.retain(|item| match &item.stream {
            Some(Stream::Drag(id, session)) if id == sender => drag.is_some_and(|d| d != session),
            Some(Stream::Position(id)) if id == sender => drag.is_some(),
            _ => true,
        });
        (before - self.backlog.len()) as u64
    }

    fn write(queue: &mut Queue, raw: &str, stats: &mut Stats) -> Result<()> {
        queue.publish_inner(raw, true)?;
        stats.forwarded += 1;
        Ok(())
    }

    pub fn send(
        &mut self,
        raw: &str,
        line: &str,
        exclude: &str,
        defer: bool,
        stats: &mut Stats,
    ) -> Result<()> {
        if !self.pending() {
            match Self::write(&mut self.queue, raw, stats) {
                Err(Error::InUse) => {}
                result => return result,
            }
        }
        if !defer {
            return Err(Error::InUse);
        }
        if raw.len() > self.queue.slot_size() as usize {
            return Err(Error::Oversize(self.queue.slot_size()));
        }
        let (topic, data) = split(line);
        let stream = match topic {
            "LIP" => Some(Stream::Pose(split(data).0.into())),
            "PEER_POS" => Some(Stream::Position(exclude.into())),
            "PEER_DRAG" => serde_json::from_str::<PetUpdate>(data)
                .ok()
                .and_then(|v| v.drag_id)
                .map(|d| Stream::Drag(exclude.into(), d)),
            _ => None,
        };
        if stream.is_some() {
            if let Some(i) = self.backlog.iter().position(|d| d.stream == stream) {
                self.backlog.remove(i);
                stats.coalesced += 1;
            }
        }
        if self.backlog.len() >= self.queue.slot_count() as usize {
            // Retain the same most-recent window as a v1 ring would.
            self.backlog.pop_front();
            stats.publish_errors += 1;
            eprintln!("pet-ipc: stalled output exceeded the v1 retention window");
        }
        self.backlog.push_back(Deferred {
            raw: raw.into(),
            stream,
            queued: Instant::now(),
        });
        Ok(())
    }

    pub fn flush(&mut self, stats: &mut Stats) {
        while let Some(item) = self.backlog.front() {
            if matches!(item.stream, Some(Stream::Pose(_)))
                && item.queued.elapsed() >= Duration::from_millis(750)
            {
                // The pet's own expiry already closed the mouth.
                stats.dropped_transient += 1;
            } else {
                match Self::write(&mut self.queue, &item.raw, stats) {
                    Err(Error::InUse) => break,
                    Err(error) => {
                        stats.publish_errors += 1;
                        eprintln!("pet-ipc: deferred output failed: {error}");
                    }
                    Ok(()) => {}
                }
            }
            self.backlog.pop_front();
        }
    }
}
