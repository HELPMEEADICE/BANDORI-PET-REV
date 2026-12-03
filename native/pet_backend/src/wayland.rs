//! Native xdg-toplevel integration. Only the compositor knows a Wayland
//! surface's desktop origin and the cursor position outside that surface.
use std::time::{Duration, Instant};

use dbus::blocking::Connection;
use pet_window::placement::MonitorInfo;
use serde::Deserialize;
use winit::monitor::MonitorHandle;

pub const APP_ID: &str = "io.github.bandoripet.BandoriPet";
const INTERFACE: &str = "io.github.bandoripet.NativePet1";
const PATH: &str = "/io/github/bandoripet/NativePet1";

pub fn session() -> bool {
    std::env::var_os("WAYLAND_DISPLAY").is_some_and(|s| !s.is_empty())
        || std::env::var("XDG_SESSION_TYPE").is_ok_and(|s| s.eq_ignore_ascii_case("wayland"))
}

/// Express every output in the current role's backing-pixel units.
pub fn monitors(outputs: impl Iterator<Item = MonitorHandle>, scale: f64) -> Vec<MonitorInfo> {
    outputs
        .enumerate()
        .map(|(i, m)| {
            let pos = m.position().to_logical::<f64>(m.scale_factor());
            let size = m.size().to_logical::<f64>(m.scale_factor());
            let rect = [pos.x, pos.y, size.width, size.height].map(|n| (n * scale).round() as i32);
            MonitorInfo {
                name: m.name().unwrap_or_default(),
                manufacturer: String::new(),
                model: String::new(),
                serial: String::new(),
                geometry: rect,
                work: rect,
                is_primary: i == 0,
            }
        })
        .collect()
}

pub struct Desktop {
    bus: Option<Connection>,
    token: String,
    // Values on the wire are compositor logical coordinates.
    sample: Option<([f64; 4], Instant)>,
    target: Option<[i32; 2]>,
    pending_origin: Option<[i32; 2]>,
    outputs: Vec<Output>,
    pub overlay: bool,
    pub cleared: bool,
}

#[derive(Deserialize)]
struct Output {
    name: String,
    geometry: [f64; 4],
    work: [f64; 4],
}

#[derive(Deserialize)]
struct Update {
    sample: [f64; 4],
    outputs: Option<Vec<Output>>,
}

impl Desktop {
    pub fn new() -> Self {
        let mut bytes = [0; 16];
        getrandom::fill(&mut bytes).expect("Linux random source unavailable");
        let token = u128::from_ne_bytes(bytes);
        let bus = Connection::new_session()
            .and_then(|conn| {
                conn.request_name(
                    format!("io.github.bandoripet.NativePet.p{}", std::process::id()),
                    false,
                    false,
                    true,
                )?;
                Ok(conn)
            })
            .map_err(|err| tracing::warn!(%err, "Wayland companion bus unavailable"))
            .ok();
        Self {
            bus,
            token: format!("{token:032x}"),
            sample: None,
            target: None,
            pending_origin: None,
            outputs: Vec::new(),
            overlay: false,
            cleared: false,
        }
    }

    pub fn title(&self, title: &str) -> String {
        format!(
            "{title} [bandoripet-native:p{}:{}]",
            std::process::id(),
            self.token
        )
    }

    pub fn set_position(&mut self, x: i32, y: i32, scale: f64) {
        self.target = Some([x, y].map(|n| (f64::from(n) / scale).round() as i32));
        self.pending_origin = self.target;
    }

    /// The desktop script bounds its requests to one in flight per role.
    pub fn poll(&mut self) -> bool {
        let Some(bus) = &self.bus else { return false };
        let channel = bus.channel();
        if channel.read_write(Some(Duration::ZERO)).is_err() {
            return false;
        }
        let mut first_layout = false;
        while let Some(message) = channel.pop_message() {
            if message.msg_type() != dbus::MessageType::MethodCall
                || message.interface().as_deref() != Some(INTERFACE)
                || message.path().as_deref() != Some(PATH)
                || message.member().as_deref() != Some("Exchange")
            {
                if let Some(reply) = dbus::channel::default_reply(&message) {
                    let _ = channel.send(reply);
                }
                continue;
            }
            let mut response = String::new();
            if let Ok((token, json)) = message.read2::<&str, &str>() {
                if token == self.token {
                    if let Ok(update) = serde_json::from_str::<Update>(json) {
                        let sample = update.sample;
                        if let Some(outputs) = update.outputs {
                            first_layout |= self.outputs.is_empty() && !outputs.is_empty();
                            self.outputs = outputs;
                        }
                        if self.sample.is_none() {
                            tracing::info!("Wayland compositor companion connected");
                        }
                        tracing::trace!(?sample, "Wayland pointer and surface origin");
                        self.sample = Some((sample, Instant::now()));
                        if self.target.is_none() {
                            self.pending_origin = None;
                        }
                        response = serde_json::json!({"position": self.target.take(), "overlay": self.overlay}).to_string();
                    }
                }
            }
            let _ = channel.send(message.method_return().append1(response));
        }
        first_layout
    }

    pub fn monitors(&self, scale: f64) -> Vec<MonitorInfo> {
        let physical = |n: f64| (n * scale).round() as i32;
        self.outputs
            .iter()
            .enumerate()
            .map(|(i, o)| MonitorInfo {
                name: o.name.clone(),
                geometry: o.geometry.map(physical),
                work: o.work.map(physical),
                manufacturer: String::new(),
                model: String::new(),
                serial: String::new(),
                is_primary: i == 0,
            })
            .collect()
    }

    fn sample(&self) -> Option<[f64; 4]> {
        let (sample, at) = self.sample?;
        (at.elapsed() < Duration::from_millis(750)).then_some(sample)
    }

    pub fn pointer(&self, scale: f64) -> Option<(f32, f32)> {
        let [x, y, ..] = self.sample()?;
        Some(((x * scale) as f32, (y * scale) as f32))
    }

    pub fn origin(&self, scale: f64) -> Option<(i32, i32)> {
        let [_, _, x, y] = self.sample()?;
        if let Some([x, y]) = self.pending_origin {
            return Some((
                (x as f64 * scale).round() as i32,
                (y as f64 * scale).round() as i32,
            ));
        }
        Some(((x * scale).round() as i32, (y * scale).round() as i32))
    }

    pub fn screen_bounds(&self, center: (f32, f32), scale: f64) -> Option<(f32, f32, f32, f32)> {
        let point = (f64::from(center.0) / scale, f64::from(center.1) / scale);
        let output = self.outputs.iter().find(|output| {
            let [x, y, w, h] = output.geometry;
            (x..x + w).contains(&point.0) && (y..y + h).contains(&point.1)
        })?;
        let [x, y, w, h] = output.geometry.map(|v| (v * scale) as f32);
        Some((x, y, x + w, y + h))
    }
}
