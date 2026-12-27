//! The UI binds one reminder utterance. No Python objects, Qt timer, or
//! IPC calls on the PortAudio callback thread are needed to advance it.
use pet_audio::{DevicePlayback, Pose};
use pet_ipc::{lip::LipFrame, Queue};
use std::path::PathBuf;
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

const TICK: Duration = Duration::from_millis(33);

#[derive(Default)]
pub struct State {
    pub device: DevicePlayback,
    active: bool,
    final_packet: bool,
    stop: bool,
}

#[derive(Default)]
pub struct Output {
    pub state: Mutex<State>,
    wake: Condvar,
}

impl Output {
    pub fn queued(&self, state: &mut State) {
        state.final_packet = false;
        if !state.active {
            state.active = true;
            self.wake.notify_one();
        }
    }

    pub fn finish_input(&self) {
        self.state.lock().unwrap().final_packet = true;
        self.wake.notify_one();
    }
}

pub struct LipClock {
    output: Arc<Output>,
    thread: Option<JoinHandle<()>>,
}

impl LipClock {
    pub fn start(
        output: Arc<Output>,
        path: PathBuf,
        sender: String,
        character: String,
    ) -> std::io::Result<Self> {
        let target = Arc::clone(&output);
        let thread = thread::Builder::new()
            .name("reminder-lip".into())
            .spawn(move || {
                let mut queue = match Queue::attach(&path, true) {
                    Ok(queue) => Some(queue),
                    Err(error) => {
                        // A missing UI session must not silence a reminder.
                        eprintln!("Reminder lip IPC unavailable: {error}");
                        None
                    }
                };
                let mut frame = LipFrame::new(sender, &character);
                drive(&target, |pose| {
                    let Some(bus) = queue.as_mut() else { return };
                    if let Err(error) = frame.publish(bus, pose.open, pose.form) {
                        eprintln!("Reminder lip IPC failed: {error}");
                        queue = None;
                    }
                });
            })?;
        Ok(Self {
            output,
            thread: Some(thread),
        })
    }
}

impl Drop for LipClock {
    fn drop(&mut self) {
        self.output.state.lock().unwrap().stop = true;
        self.output.wake.notify_one();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

fn drive(output: &Output, mut publish: impl FnMut(Pose)) {
    loop {
        // The same mutex covers enqueue and the idle transition. A late
        // streaming packet cannot race a completed tick into a lost wakeup.
        let state = output.state.lock().unwrap();
        let state = output
            .wake
            .wait_while(state, |s| !s.active && !s.final_packet && !s.stop)
            .unwrap();
        if state.final_packet && !state.active && !state.stop {
            // Do not close between streaming chunks. Once the producer
            // finishes and the last sample drains, stop PortAudio's callbacks.
            let mut state = state;
            state.device.reset();
            state.final_packet = false;
            continue;
        }
        let (mut state, _) = output
            .wake
            .wait_timeout_while(state, TICK, |s| !s.stop)
            .unwrap();
        if state.stop {
            let reset = state.active;
            drop(state);
            if reset {
                publish(Pose::default());
            }
            return;
        }
        let pose = match state.device.tick() {
            Ok((_, pose, finished)) => {
                state.active = !finished;
                pose
            }
            Err(error) => {
                eprintln!("TTS playback failed: {error}");
                state.device.reset();
                state.active = false;
                Pose::default()
            }
        };
        drop(state);
        publish(pose);
    }
}
