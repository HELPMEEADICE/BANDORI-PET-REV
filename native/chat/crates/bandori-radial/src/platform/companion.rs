//! Speak the existing per-surface KDE/GNOME companion protocol directly.
//! The NativePet variant has a single surface per PID. Radial overlays must
//! use PetWayland1, which also carries a distinct surface id in each title.
use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use zbus::blocking::{connection::Builder, Connection};
use zbus::object_server::SignalEmitter;

use super::Result;
use crate::geometry::Screen;

const INTERFACE: &str = "io.github.bandoripet.PetWayland1";
const ROLE: &str = "radial_overlay";
const PATH: &str = "/io/github/bandoripet/PetWayland1";

#[derive(Clone)]
struct Record {
    output: String,
    rect: [i32; 4],
    pending: bool,
}

#[derive(Clone)]
struct Peer {
    token: String,
    overlays: Arc<Mutex<HashMap<String, Record>>>,
}

#[zbus::interface(name = "io.github.bandoripet.PetWayland1")]
impl Peer {
    // KWin polls Exchange; consume each requested move only once.
    fn exchange(&self, token: &str, surface: &str, sample: &str) -> String {
        if token != self.token || serde_json::from_str::<[f64; 4]>(sample).is_err() {
            return String::new();
        }
        let Ok(mut overlays) = self.overlays.lock() else {
            return String::new();
        };
        let Some(record) = overlays.get_mut(surface) else {
            return String::new();
        };
        if !std::mem::take(&mut record.pending) {
            return String::new();
        }
        serde_json::json!({"position": &record.rect[..2]}).to_string()
    }

    // GNOME requests a replay after tracking a new window or restarting.
    async fn companion_ready(
        &self,
        _version: &str,
        token: &str,
        #[zbus(signal_emitter)] emitter: SignalEmitter<'_>,
    ) -> bool {
        if token != self.token {
            return false;
        }
        let Ok(snapshot) = self.overlays.lock().map(|map| map.clone()) else {
            return false;
        };
        for (id, record) in snapshot {
            let [x, y, w, h] = record.rect;
            let msg = (id, ROLE, record.output, x, y, w, h, "game_overlay", token);
            if emitter
                .emit(INTERFACE, "SurfaceUpsert", &msg)
                .await
                .is_err()
            {
                return false;
            }
        }
        true
    }

    fn companion_gone(&self, token: &str) -> bool {
        token == self.token
    }

    // A full-output overlay receives button events locally. No global pointer
    // state needs to be retained.
    fn push_pointer(&self, _x: f64, _y: f64, _buttons: i32, _time: i32, token: &str) -> bool {
        token == self.token
    }

    #[allow(clippy::too_many_arguments)] // PetWayland1's existing D-Bus signature
    fn geometry_applied(
        &self,
        surface: &str,
        _output: &str,
        _x: i32,
        _y: i32,
        _w: i32,
        _h: i32,
        token: &str,
    ) -> bool {
        token == self.token
            && self
                .overlays
                .lock()
                .is_ok_and(|map| map.contains_key(surface))
    }
}

pub(super) struct Companion {
    _bus: Option<Connection>,
    peer: Peer,
}

fn nonce() -> Result<u128> {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).map_err(|e| e.to_string())?;
    Ok(u128::from_ne_bytes(bytes))
}

impl Companion {
    pub(super) fn connect() -> Result<Self> {
        let peer = Peer {
            token: format!("{:032x}", nonce()?),
            overlays: Arc::default(),
        };
        let service = format!("io.github.bandoripet.PetWayland.p{}", std::process::id());
        let bus = Builder::session()
            .and_then(|builder| builder.name(service)?.serve_at(PATH, peer.clone())?.build())
            .map_err(|error| eprintln!("Wayland companion unavailable: {error}"))
            .ok();
        Ok(Self { _bus: bus, peer })
    }

    pub(super) fn register(&self, screen: &Screen) -> Result<Registration> {
        let id = format!("{:032x}", nonce()?);
        let record = Record {
            output: screen.name.clone(),
            rect: screen.available,
            pending: true,
        };
        self.peer
            .overlays
            .lock()
            .map_err(|_| "companion record lock poisoned")?
            .insert(id.clone(), record);
        Ok(Registration {
            peer: self.peer.clone(),
            id,
        })
    }
}

pub(super) struct Registration {
    peer: Peer,
    id: String,
}

impl Registration {
    pub(super) fn title(&self) -> String {
        format!(
            "BandoriPet [bandoripet:p{}:{}:{}:{ROLE}]",
            std::process::id(),
            self.peer.token,
            self.id
        )
    }
}

impl Drop for Registration {
    fn drop(&mut self) {
        // Destroying the actual toplevel triggers KWin's windowRemoved and
        // GNOME's unmanaged, both keyed by the original surface id.
        if let Ok(mut map) = self.peer.overlays.lock() {
            map.remove(&self.id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn companion_routes_and_expires_surface_positions() {
        let peer = Peer {
            token: "abcd".into(),
            overlays: Arc::default(),
        };
        let companion = Companion {
            peer: peer.clone(),
            _bus: None,
        };
        let screen = Screen {
            name: "DP-2".into(),
            geometry: [-1280, 0, 1280, 800],
            available: [-1280, 32, 1280, 768],
            scale: 1.25,
        };
        let a = companion.register(&screen).unwrap();
        let b = companion.register(&screen).unwrap();
        assert_ne!(a.title(), b.title());
        assert!(a.title().ends_with(":radial_overlay]"));
        let sample = "[1,2,3,4]";
        assert!(peer.exchange("bad", &a.id, sample).is_empty());
        assert!(peer.exchange("abcd", &a.id, "bad").is_empty());
        assert_eq!(
            peer.exchange("abcd", &a.id, sample),
            r#"{"position":[-1280,32]}"#
        );
        assert!(peer.exchange("abcd", &a.id, sample).is_empty());
        let id = b.id.clone();
        drop(b);
        assert!(peer.exchange("abcd", &id, sample).is_empty());
    }
}
