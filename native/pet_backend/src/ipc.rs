//! Application routing over the shared pet-ipc core.
use std::io;
use std::path::Path;

use pet_ipc::{Envelope, Queue};

fn io_error(error: pet_ipc::Error) -> io::Error {
    io::Error::other(error)
}

pub struct Bus {
    inbound: Queue,
    reliable: Queue,
    broadcast: Queue,
    control: Queue,
    registration_position_pending: bool,
    pub id: String,
}

impl Bus {
    pub fn attach(paths: &[String]) -> io::Result<Self> {
        if paths.len() != 4 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "IPC needs four queue paths",
            ));
        }
        Ok(Self {
            inbound: Queue::attach(Path::new(&paths[0]), true).map_err(io_error)?,
            reliable: Queue::attach(Path::new(&paths[1]), true).map_err(io_error)?,
            broadcast: Queue::attach(Path::new(&paths[2]), true).map_err(io_error)?,
            control: Queue::attach(Path::new(&paths[3]), true).map_err(io_error)?,
            registration_position_pending: false,
            id: format!("native-pet-{}", std::process::id()),
        })
    }

    pub fn register(&mut self, character: &str) -> io::Result<()> {
        self.send(&format!("REGISTER\tPET\t{character}"), true)?;
        self.registration_position_pending = true;
        Ok(())
    }

    pub fn position(&mut self, line: &str, exiting: bool) -> io::Result<()> {
        // The main reader can drain the ordinary ring before the reliable
        // ring. Keep the first valid geometry ordered behind registration,
        // including after a heartbeat reconnect, without publishing twice.
        // UNREGISTER is reliable and can overtake a final transient update.
        self.send(line, exiting || self.registration_position_pending)?;
        self.registration_position_pending = false;
        Ok(())
    }

    pub fn send(&mut self, line: &str, reliable: bool) -> io::Result<()> {
        let raw = pet_ipc::message::encode(&self.id, line, "", "", reliable);
        let result = if reliable {
            self.reliable.publish(&raw).map_err(io_error)
        } else {
            self.inbound.publish(&raw).map_err(io_error)
        };
        if reliable {
            if let Err(error) = &result {
                eprintln!("native IPC: reliable publish failed: {error}");
            }
        }
        result
    }

    pub fn read(&mut self) -> io::Result<Vec<String>> {
        // Process lifecycle/control messages after older lossy positions.
        let broadcast_drops = self.broadcast.dropped_messages();
        let control_drops = self.control.dropped_messages();
        let mut raw = self.broadcast.read().map_err(io_error)?;
        raw.extend(self.control.read().map_err(io_error)?);
        if self.broadcast.dropped_messages() > broadcast_drops {
            eprintln!(
                "native IPC: broadcast ring lost {} messages",
                self.broadcast.dropped_messages() - broadcast_drops
            );
        }
        if self.control.dropped_messages() > control_drops {
            // v1 has no acknowledgments. Never hide a control-lane overrun.
            eprintln!(
                "native IPC: CONTROL ring lost {} messages",
                self.control.dropped_messages() - control_drops
            );
        }
        Ok(raw
            .into_iter()
            .filter_map(|line| {
                let e: Envelope = match serde_json::from_str(&line) {
                    Ok(envelope) => envelope,
                    Err(error) => {
                        eprintln!("native IPC: invalid envelope: {error}");
                        return None;
                    }
                };
                (e.exclude != self.id).then_some(e.line)
            })
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(root: &Path) -> ([Queue; 4], Vec<String>) {
        let paths = ["in", "reliable", "broadcast", "control"].map(|s| root.join(s));
        let queues = paths.each_ref().map(|p| Queue::create(p, 32, 512).unwrap());
        (
            queues,
            paths
                .iter()
                .map(|p| p.to_string_lossy().into_owned())
                .collect(),
        )
    }

    fn read(queue: &mut Queue, reliable: bool) -> Vec<(String, String)> {
        let frames = queue.read().unwrap();
        assert_eq!(queue.dropped_messages(), 0);
        frames
            .iter()
            .map(|frame| {
                let e: Envelope = serde_json::from_str(frame).unwrap();
                assert_eq!(e.reliable, reliable);
                (e.sender, e.line)
            })
            .collect()
    }

    #[test]
    fn position_retry_stays_on_same_lane_as_registration() {
        let temp = tempfile::tempdir().unwrap();
        let (mut queues, paths) = fixture(temp.path());
        let mut bus = Bus::attach(&paths).unwrap();
        bus.register("test").unwrap();
        assert!(bus.position(&"x".repeat(1024), false).is_err());
        bus.position("PEER_POS\t{}", false).unwrap();
        bus.position("PEER_POS\t{\"x\":10}", false).unwrap();
        bus.position("PEER_POS\t{\"x\":20}", true).unwrap();
        bus.send("UNREGISTER\tPET\ttest", true).unwrap();
        assert_eq!(
            read(&mut queues[0], false),
            [(bus.id.clone(), "PEER_POS\t{\"x\":10}".into())]
        );
        assert_eq!(
            read(&mut queues[1], true),
            [
                (bus.id.clone(), "REGISTER\tPET\ttest".into()),
                (bus.id.clone(), "PEER_POS\t{}".into()),
                (bus.id.clone(), "PEER_POS\t{\"x\":20}".into()),
                (bus.id.clone(), "UNREGISTER\tPET\ttest".into()),
            ]
        );
    }

    #[test]
    fn ten_heartbeat_bursts_fit_a_32_slot_ring_without_duplicate_positions() {
        let temp = tempfile::tempdir().unwrap();
        let (mut queues, paths) = fixture(temp.path());
        let mut pets = (0..10)
            .map(|i| {
                let mut bus = Bus::attach(&paths).unwrap();
                bus.id = format!("native-pet-{i}");
                bus
            })
            .collect::<Vec<_>>();
        for tick in 0..8 {
            let mut reliable = Vec::new();
            let mut ordinary = Vec::new();
            for (i, bus) in pets.iter_mut().enumerate() {
                bus.register(&format!("pet-{i}")).unwrap();
                reliable.push((bus.id.clone(), format!("REGISTER\tPET\tpet-{i}")));
                bus.send("NATIVE_EVENT\t{\"event\":\"presentation\"}", true)
                    .unwrap();
                reliable.push((
                    bus.id.clone(),
                    "NATIVE_EVENT\t{\"event\":\"presentation\"}".into(),
                ));
                for step in 0..4 {
                    let position = format!("PEER_POS\t{{\"x\":{}}}", tick * 4 + step);
                    bus.position(&position, false).unwrap();
                    let lane = if step == 0 {
                        &mut reliable
                    } else {
                        &mut ordinary
                    };
                    lane.push((bus.id.clone(), position));
                }
            }
            assert_eq!(read(&mut queues[0], false), ordinary);
            assert_eq!(read(&mut queues[1], true), reliable);
        }
    }
}
