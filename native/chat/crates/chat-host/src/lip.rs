//! Playback workers share one transient queue. A new job for the same
//! character supersedes its predecessor, including delayed cancellation.
use pet_ipc::{lip::LipFrame, message, Queue};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
};

pub(super) struct LipLane {
    queue: Queue,
    sender: String,
    generation: u64,
    active: HashMap<String, u64>,
}

impl LipLane {
    pub(super) fn new(queue: Queue, sender: String) -> Arc<Mutex<Self>> {
        Arc::new(Mutex::new(Self {
            queue,
            sender,
            generation: 0,
            active: HashMap::new(),
        }))
    }

    pub(super) fn send(&mut self, line: &str) -> pet_ipc::Result<()> {
        self.queue
            .publish(&message::encode(&self.sender, line, "", "", false))
    }

    pub(super) fn stop(&mut self) {
        for character in std::mem::take(&mut self.active).keys() {
            let _ = self.send(&format!("LIP\t{character}\t0.000\t0.000"));
        }
    }
}

pub(super) struct LipStream {
    lane: Weak<Mutex<LipLane>>,
    character: String,
    generation: u64,
    frame: LipFrame,
    neutral: bool,
}

impl LipStream {
    pub(super) fn start(lane: &Arc<Mutex<LipLane>>, character: &str) -> Option<Self> {
        if character.is_empty() || character.contains(['\t', '\r', '\n']) {
            return None;
        }
        let mut state = lane.lock().ok()?;
        state.generation = state.generation.wrapping_add(1);
        let generation = state.generation;
        if state.active.insert(character.into(), generation).is_some() {
            let _ = state.send(&format!("LIP\t{character}\t0.000\t0.000"));
        }
        Some(Self {
            lane: Arc::downgrade(lane),
            character: character.into(),
            generation,
            frame: LipFrame::new(state.sender.clone(), character),
            neutral: true,
        })
    }

    pub(super) fn sample(&mut self, open: f32, form: f32) {
        let neutral = open == 0. && form == 0.;
        if neutral && self.neutral {
            return;
        }
        let Some(lane) = self.lane.upgrade() else {
            return;
        };
        let Ok(mut state) = lane.lock() else { return };
        if state.active.get(&self.character) == Some(&self.generation)
            && self.frame.publish(&mut state.queue, open, form).is_ok()
        {
            self.neutral = neutral;
        }
    }
}

impl Drop for LipStream {
    fn drop(&mut self) {
        self.sample(0., 0.);
        let Some(lane) = self.lane.upgrade() else {
            return;
        };
        let Ok(mut state) = lane.lock() else { return };
        if state.active.get(&self.character) == Some(&self.generation) {
            state.active.remove(&self.character);
        }
    }
}
