//! Request-scoped application state. A new SHOW replaces only its own character.
use crate::{
    animation::{Frame, HIDE, LOCK, SHOW},
    geometry::{hit, offsets, Hit, Placement, Point, Position, Screen},
    ipc,
    render::{Item, Renderer},
};
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};

#[derive(Deserialize)]
struct Message {
    version: u8,
    #[serde(default)]
    character_id: String,
    #[serde(default)]
    request_id: u64,
    #[serde(default)]
    items: Vec<Item>,
    locked: Option<bool>,
    #[serde(flatten)]
    position: Position,
}

pub enum Input {
    Move(f64, f64),
    Leave,
    Down,
    Up,
    Outside,
    Escape,
}
enum Phase {
    Opening(Instant),
    Open,
    Closing(Instant, Frame),
}
struct Flip {
    start: Instant,
    switched: bool,
}
pub struct View {
    pub revision: u64,
    pub pixels: Vec<u8>,
    pub placement: Placement,
    pub request_id: u64,
    position: Position,
    phase: Phase,
    flip: Option<Flip>,
    offsets: Vec<Point>,
    frame: Frame,
    items: Vec<Item>,
    hover: Hit,
    pointer: Option<[f64; 2]>,
    pressed: Option<usize>,
    locked: bool,
    dirty: bool,
}
fn elapsed(now: Instant, start: Instant) -> f64 {
    now.duration_since(start).as_secs_f64() * 1000.
}
fn event(cmd: &str, id: &str, request: u64, field: &str, value: serde_json::Value) {
    let data = json!({"version":1,"character_id":id,"request_id":request, (field):value});
    ipc::emit(format!("{cmd}\t{data}"));
}
fn state(id: &str, request: u64, status: &str) {
    event("STATE", id, request, "state", json!(status));
}

impl View {
    pub fn positions(&self) -> &[Point] {
        &self.frame.positions
    }
    pub fn interactive(&self, x: f64, y: f64) -> bool {
        hit(self.positions(), x, y) != Hit::Outside
    }
    pub fn cursor(&self) -> &'static str {
        match self.hover {
            Hit::Item(i) if self.items[i].enabled => "pointer",
            Hit::Item(_) => "forbidden",
            _ => "default",
        }
    }
    fn close(&mut self, now: Instant) {
        if !matches!(self.phase, Phase::Closing(..)) {
            self.phase = Phase::Closing(now, self.frame.clone());
            self.pressed = None;
        }
    }
    fn refresh_hover(&mut self) {
        let next = self
            .pointer
            .map_or(Hit::Outside, |[x, y]| hit(self.positions(), x, y));
        self.dirty |= next != self.hover;
        self.hover = next;
    }
    fn advance(&mut self, now: Instant, id: &str) -> bool {
        match &self.phase {
            Phase::Opening(start) => {
                let t = elapsed(now, *start);
                self.frame = Frame::open(&self.offsets, t);
                self.dirty = true;
                if t >= SHOW {
                    self.phase = Phase::Open;
                }
            }
            Phase::Closing(start, initial) => {
                let t = elapsed(now, *start);
                if t >= HIDE {
                    return false;
                }
                self.frame = initial.close(&self.offsets, t);
                self.dirty = true;
            }
            Phase::Open => {}
        }
        if let Some(flip) = self.flip.as_mut() {
            let t = elapsed(now, flip.start);
            if self.frame.lock(t) && !flip.switched {
                self.locked = !self.locked;
                flip.switched = true;
                event("LOCK", id, self.request_id, "locked", json!(self.locked));
            }
            self.dirty = true;
            if t >= LOCK {
                self.flip = None;
            }
        }
        self.refresh_hover();
        true
    }
}

#[derive(Default)]
pub struct Host {
    pub views: HashMap<String, View>,
    sessions: HashMap<String, u64>,
    awaiting_hook: std::collections::HashSet<String>,
    renderer: Option<Renderer>,
    revision: u64,
    spare: Vec<u8>,
}

impl Host {
    pub fn retained(&self, id: &str) -> bool {
        self.sessions.contains_key(id)
    }
    pub fn command(&mut self, line: &str) -> bool {
        if line == "EXIT" {
            return false;
        }
        if let Some((cmd, raw)) = line.split_once('\t') {
            match serde_json::from_str::<Message>(raw) {
                Ok(msg) if msg.version == 1 => self.receive(cmd, msg, Instant::now()),
                _ => eprintln!("radial: invalid {cmd} payload or protocol version"),
            }
        }
        ipc::emit("ACK".into());
        true
    }
    fn receive(&mut self, cmd: &str, msg: Message, now: Instant) {
        let id = msg.character_id;
        let request = msg.request_id;
        let current = self.sessions.get(&id).copied();
        match cmd {
            "SHOW" if !id.is_empty() && request > current.unwrap_or(0) && !msg.items.is_empty() => {
                self.awaiting_hook.remove(&id);
                let offsets = offsets(msg.items.len());
                let placement = msg.position.place(&offsets);
                let pixels = self
                    .views
                    .remove(&id)
                    .map(|v| v.pixels)
                    .unwrap_or_else(|| std::mem::take(&mut self.spare));
                let mut view = View {
                    revision: 0,
                    pixels,
                    placement,
                    position: msg.position,
                    request_id: request,
                    phase: Phase::Opening(now),
                    flip: None,
                    frame: Frame::open(&offsets, 0.),
                    offsets,
                    items: msg.items,
                    hover: Hit::Outside,
                    pointer: None,
                    pressed: None,
                    locked: msg.locked.unwrap_or(false),
                    dirty: true,
                };
                // Resolve fonts and generate the first tile set before starting the clock.
                self.renderer.get_or_insert_with(Renderer::default).paint(
                    &view.items,
                    &view.frame,
                    view.hover,
                    view.locked,
                    view.placement.screen.scale,
                    &mut view.pixels,
                );
                view.phase = Phase::Opening(Instant::now());
                self.sessions.insert(id.clone(), request);
                state(&id, request, "OPEN");
                self.views.insert(id, view);
            }
            "CLOSE" if current == Some(request) => {
                self.awaiting_hook.remove(&id);
                if let Some(v) = self.views.get_mut(&id) {
                    v.close(now)
                }
            }
            "DROP" if current == Some(request) => {
                self.awaiting_hook.remove(&id);
                self.sessions.remove(&id);
                if self.views.remove(&id).is_some() {
                    state(&id, request, "CLOSED");
                }
            }
            // Standalone protocol v1 clients may still approve an action. Only
            // the Rust application may spawn or redirect a chat process.
            "CHAT" if current == Some(request) && self.awaiting_hook.remove(&id) => {
                ipc::emit(format!(
                    "CHAT_ERROR\t{}",
                    json!({
                        "message": "Missing Rust chat owner. Send ACT to BandoriPet."
                    })
                ));
            }
            "SCREENS" => self.relayout(msg.position.screens, msg.position.cursor),
            "SYNC" => {
                if let Some(locked) = msg.locked {
                    for view in self.views.values_mut() {
                        if locked != view.locked {
                            view.locked = locked;
                            view.flip = None;
                            view.dirty = true;
                            view.frame.center_opacity = 1.;
                            view.frame.center_scale = 1.;
                        }
                    }
                }
            }
            _ => {}
        }
    }
    pub fn relayout(&mut self, screens: Vec<Screen>, cursor: Point) {
        for view in self.views.values_mut() {
            view.position.screens.clone_from(&screens);
            view.position.cursor = cursor;
            view.placement = view.position.place(&view.offsets);
            view.dirty = true;
        }
    }
    pub fn input(&mut self, id: &str, input: Input) {
        let Some(v) = self.views.get_mut(id) else {
            return;
        };
        if matches!(v.phase, Phase::Closing(..)) {
            return;
        }
        let now = Instant::now();
        match input {
            Input::Move(x, y) => {
                v.pointer = Some([x, y]);
                v.refresh_hover();
            }
            Input::Leave => {
                v.pointer = None;
                v.refresh_hover();
            }
            Input::Outside | Input::Escape => v.close(now),
            Input::Down => match v.hover {
                Hit::Item(i) if v.items[i].enabled => v.pressed = Some(i),
                Hit::Center if v.flip.is_none() => {
                    v.flip = Some(Flip {
                        start: now,
                        switched: false,
                    })
                }
                Hit::Outside => v.close(now),
                _ => {}
            },
            Input::Up => {
                if let Some(i) = v.pressed.take() {
                    let action = &v.items[i].action;
                    self.awaiting_hook.insert(id.into());
                    event("ACT", id, v.request_id, "action", json!(action));
                    v.close(now);
                }
            }
        }
    }
    pub fn tick(&mut self) -> Option<Duration> {
        self.tick_at(Instant::now())
    }
    fn tick_at(&mut self, now: Instant) -> Option<Duration> {
        let mut animating = false;
        let mut opening = false;
        self.views.retain(|id, v| {
            if !v.advance(now, id) {
                state(id, v.request_id, "CLOSED");
                self.spare = std::mem::take(&mut v.pixels);
                return false;
            }
            animating |= !matches!(v.phase, Phase::Open) || v.flip.is_some();
            // The first frame may round to entirely transparent. Take one
            // early sample, then return to the normal animation cadence.
            opening |= v.revision == 0 && matches!(v.phase, Phase::Opening(_));
            if v.dirty {
                self.renderer.as_mut().unwrap().paint(
                    &v.items,
                    &v.frame,
                    v.hover,
                    v.locked,
                    v.placement.screen.scale,
                    &mut v.pixels,
                );
                self.revision += 1;
                v.revision = self.revision;
                v.dirty = false;
            }
            true
        });
        animating.then_some(Duration::from_millis(if opening { 1 } else { 6 }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn transparent_opening_gets_one_early_sample_then_returns_to_normal_cadence() {
        let mut host = Host::default();
        let msg = json!({"character_id":"sample","version":1,"request_id":1,
            "items":[{"action":"motion","color":[0,80,100]}]});
        assert!(host.command(&format!("SHOW\t{msg}")));
        let Phase::Opening(start) = host.views["sample"].phase else {
            panic!("expected opening animation")
        };
        assert_eq!(host.tick_at(start), Some(Duration::from_millis(1)));
        let center_alpha = (190 * 380 + 190) * 4 + 3;
        assert!(host.views["sample"].frame.center_opacity.abs() <= f64::EPSILON);
        assert_eq!(host.views["sample"].pixels[center_alpha], 0);
        let first = start + Duration::from_millis(1);
        assert_eq!(host.tick_at(first), Some(Duration::from_millis(6)));
        assert!(host.views["sample"].frame.center_opacity > 1. / 255.);
        assert!(host.views["sample"].pixels[center_alpha] > 0);
        assert!(host.tick_at(start + Duration::from_millis(180)).is_none());
        assert_eq!(host.views["sample"].frame.center_opacity, 1.);
        let revision = host.views["sample"].revision;
        assert!(host.tick_at(start + Duration::from_secs(1)).is_none());
        assert_eq!(host.views["sample"].revision, revision);
    }
}
