#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]
#![allow(dead_code)] // Shared LITE components also expose preview/diagnostic APIs.

#[cfg(any(target_os = "linux", test))]
mod hyprland;
mod ipc;
mod music_service;
mod music_source;
mod owner;
mod role;
#[cfg(target_os = "linux")]
mod wayland;
#[cfg(windows)]
mod windows_input;

use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use pet_assets::ModelCache;
use pet_behavior::WindowMotionKind;
use pet_config::{Config, Live2dQuality, ModelEntry, Paths};
use serde_json::{json, Value};
use winit::application::ApplicationHandler;
use winit::event::{ElementState, MouseButton, WindowEvent};
use winit::event_loop::{ActiveEventLoop, ControlFlow, EventLoop};
use winit::window::WindowId;

struct Args {
    character: String,
    costume: String,
    path: String,
    config: PathBuf,
    root: PathBuf,
    queues: Vec<String>,
    parent: u32,
    headless: bool,
    exit_after: Option<f64>,
    assets_root: PathBuf,
    index: usize,
    restart: Option<(String, Vec<String>)>,
}

impl Args {
    fn parse() -> Result<Self, String> {
        let mut values = HashMap::new();
        let mut args = std::env::args().skip(1);
        while let Some(key) = args.next() {
            if key == "--headless" {
                values.insert(key, "true".into());
            } else {
                values.insert(
                    key.clone(),
                    args.next()
                        .ok_or_else(|| format!("missing value for {key}"))?,
                );
            }
        }
        let mut required =
            |name: &str| values.remove(name).ok_or_else(|| format!("missing {name}"));
        let character = required("--character")?;
        let costume = required("--costume")?;
        let path = required("--model-path")?;
        let config = PathBuf::from(required("--config")?);
        let root = PathBuf::from(required("--root")?);
        let queues = [
            "--inbound",
            "--reliable-inbound",
            "--broadcast",
            "--control",
        ]
        .iter()
        .map(|k| required(k))
        .collect::<Result<Vec<_>, _>>()?;
        Ok(Self {
            character,
            costume,
            path,
            config,
            root,
            queues,
            parent: values
                .get("--parent-pid")
                .map_or(Ok(0), |s| s.parse())
                .map_err(|_| "invalid --parent-pid")?,
            headless: values.contains_key("--headless"),
            exit_after: values.get("--exit-after").and_then(|s| s.parse().ok()),
            assets_root: values
                .get("--assets-root")
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from(".")),
            index: values
                .get("--index")
                .map_or(Ok(0), |s| s.parse())
                .map_err(|_| "invalid --index")?,
            restart: values
                .get("--restart-command")
                .and_then(|s| serde_json::from_str(s).ok()),
        })
    }
}

struct App {
    args: Args,
    owner: Option<owner::Owner>,
    raw_config: serde_json::Map<String, Value>,
    config: Config,
    entry: ModelEntry,
    bus: ipc::Bus,
    role: Option<role::Role>,
    #[cfg(windows)]
    release_point: windows_input::ReleasePoint,
    started: Instant,
    last_frame: Instant,
    last_heartbeat: Instant,
    last_position: Instant,
    last_interaction: Instant,
    expression_until: Option<Instant>,
    mouth: (f32, f32),
    mouth_at: Instant,
    peers: HashMap<String, Peer>,
    drag_start: Option<String>,
    pressed: bool,
    reported_state: Option<(bool, bool)>,
    last_click: Instant,
    fatal: Option<String>,
    shutdown: bool,
    stopped: bool,
    music_source: music_source::MusicSource,
    music_active: Option<bool>,
}

#[derive(Default)]
struct Peer {
    character: String,
    center: Option<(f32, f32)>,
    drag: Drag,
}

#[derive(Default)]
struct Drag {
    recent: VecDeque<Gesture>,
}

// A full smallest-platform ring's worth of separately identified gestures.
const RETAINED_GESTURES: usize = 32;

struct Gesture {
    id: String,
    total: [i32; 2],
    finished: bool,
}

impl Drag {
    fn advance(
        &mut self,
        id: &str,
        total: [i32; 2],
        finished: bool,
        ratio: f64,
    ) -> Option<[i32; 2]> {
        if id.is_empty() || !ratio.is_finite() || ratio <= 0. {
            return None;
        }
        // END and lossy samples travel on separate rings. A late END may
        // supply the final few pixels of a previous gesture, but a finished
        // gesture must not reopen even after a different drag has started.
        let latest = self.recent.front().is_some_and(|g| g.id == id);
        let gesture = if let Some(g) = self.recent.iter_mut().find(|g| g.id == id) {
            if g.finished || (!latest && !finished) {
                return None;
            }
            g
        } else {
            self.recent.truncate(RETAINED_GESTURES - 1);
            // All samples of A may have been coalesced away before its
            // reliable END arrives. If B is active, A's END must not make
            // B look stale, or B will freeze until its own END arrives.
            let index = usize::from(finished && self.recent.front().is_some_and(|g| !g.finished));
            self.recent.insert(
                index,
                Gesture {
                    id: id.into(),
                    total: [0; 2],
                    finished: false,
                },
            );
            self.recent.get_mut(index)?
        };
        // Convert both cumulative points at the receiving window's current
        // scale. Rounding individual deltas accumulates fractional DPI drift.
        let project = |v: i32| (f64::from(v) * ratio).round() as i32;
        let delta =
            std::array::from_fn(|i| project(total[i]).saturating_sub(project(gesture.total[i])));
        gesture.total = total;
        gesture.finished = finished;
        Some(delta)
    }
}

#[derive(Debug, PartialEq)]
enum Release {
    Drag(Option<String>, i32, i32),
    Click,
    None,
}

fn finish_press(
    pressed: &mut bool,
    start: &mut Option<String>,
    moved: bool,
    total: (f32, f32),
    lost_focus: bool,
) -> Release {
    let was_pressed = std::mem::take(pressed);
    let drag = start.take();
    if moved {
        Release::Drag(drag, total.0.round() as i32, total.1.round() as i32)
    } else if was_pressed && !lost_focus {
        Release::Click
    } else {
        Release::None
    }
}

impl App {
    fn new(args: Args) -> Result<Self, Box<dyn std::error::Error>> {
        let owner = owner::Owner::watch(args.parent)?;
        let Value::Object(raw_config) = serde_json::from_slice(&std::fs::read(&args.config)?)?
        else {
            return Err("config root must be an object".into());
        };
        let (config, entry) = pet_config::project_role(
            &raw_config,
            &args.character,
            &args.costume,
            &args.path,
            &args.assets_root,
        );
        let mut bus = ipc::Bus::attach(&args.queues)?;
        bus.register(&args.character)?;
        Ok(Self {
            args,
            owner,
            raw_config,
            config,
            entry,
            bus,
            role: None,
            #[cfg(windows)]
            release_point: windows_input::ReleasePoint::default(),
            started: Instant::now(),
            last_frame: Instant::now(),
            last_heartbeat: Instant::now(),
            last_position: Instant::now(),
            last_interaction: Instant::now(),
            expression_until: None,
            mouth: (0.0, 0.0),
            mouth_at: Instant::now(),
            peers: HashMap::new(),
            drag_start: None,
            pressed: false,
            reported_state: None,
            last_click: Instant::now() - Duration::from_secs(1),
            fatal: None,
            shutdown: false,
            stopped: false,
            music_source: music_source::MusicSource::new(),
            music_active: None,
        })
    }

    fn emit(&mut self, event: &str, data: Value) {
        self.send_event(event, data);
    }

    fn send_event(&mut self, event: &str, data: Value) -> bool {
        let line = format!(
            "NATIVE_EVENT\t{}",
            json!({"character": self.args.character, "costume": self.args.costume, "instance": self.bus.id, "event": event, "data": data})
        );
        if let Err(error) = self.bus.send(&line, true) {
            eprintln!("native IPC: {error}");
            return false;
        }
        true
    }

    fn report_state(&mut self) {
        let visible = self.role.as_ref().is_some_and(role::Role::presented);
        let state = (visible, visible && self.pressed);
        if self.reported_state != Some(state)
            && self.send_event("presentation", json!({"visible":state.0,"pressed":state.1}))
        {
            self.reported_state = Some(state);
        }
    }

    fn position(&mut self, save: bool) {
        let Some(role) = self.role.as_mut() else {
            return;
        };
        if save {
            role.record_placement();
        }
        if let Some((x, y, w, h)) = role.window_rect() {
            let payload = json!({"character": self.args.character, "instance": self.bus.id, "x": x, "y": y, "w": w, "h": h});
            #[cfg(windows)]
            let payload = {
                let mut payload = payload;
                if let Some(output) = role.window.current_monitor() {
                    let origin = output.position();
                    payload["output_origin"] = json!([origin.x, origin.y]);
                    payload["scale"] = json!(role.window.scale_factor());
                }
                payload
            };
            #[cfg(target_os = "linux")]
            let payload = {
                let mut payload = payload;
                if role.wayland.is_some() {
                    payload["wayland_scale"] = json!(role.window.scale_factor());
                } else if let Some(output) = role.window.current_monitor() {
                    let origin = output.position();
                    payload["output_origin"] = json!([origin.x, origin.y]);
                    payload["scale"] = json!(role.window.scale_factor());
                }
                payload
            };
            #[cfg(target_os = "macos")]
            let payload = {
                // AppKit window positions use the window's backing scale
                // for the entire desktop, including secondary screen origins.
                let mut payload = payload;
                payload["output_origin"] = json!([0, 0]);
                payload["scale"] = json!(role.window.scale_factor());
                payload
            };
            let _ = self
                .bus
                .position(&format!("PEER_POS\t{payload}"), self.stopped);
            if save {
                let mut placement = serde_json::to_value(&role.placement).unwrap();
                placement["pet_mode"] = json!(role.entry.pet_mode);
                self.emit("placement", placement);
            }
        }
    }

    fn action(&mut self, tag: &str) {
        let Some(role) = self.role.as_mut() else {
            return;
        };
        let normalized = tag
            .trim_matches(['[', ']', ' ', '\r', '\n'])
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or(tag);
        let normalized = normalized
            .rsplit_once('.')
            .map_or(normalized, |(name, _)| name);
        let mut rng = pet_util::Rng::from_entropy();
        let motion = pet_input::resolve_motion_by_tag(
            normalized,
            role.motion_names(),
            &role.character,
            &mut rng,
        );
        let expression = pet_input::resolve_expression_by_tag(
            normalized,
            role.expression_names(),
            &role.character,
        );
        if !motion.is_empty() && role.model.play_motion(&motion) {
            role.behavior
                .note_triggered_motion(self.started.elapsed().as_secs_f64());
        }
        if !expression.is_empty() {
            role.model.play_expression(&expression);
            self.expression_until = Some(Instant::now() + Duration::from_secs(3));
        }
        self.last_interaction = Instant::now();
    }

    fn release_left(&mut self, lost_focus: bool) {
        let Some(role) = self.role.as_mut() else {
            return;
        };
        let scale = role.active_drag().map_or(1., |d| d.press_scale);
        let (moved, total) = role.on_left_release();
        match finish_press(
            &mut self.pressed,
            &mut self.drag_start,
            moved,
            total,
            lost_focus,
        ) {
            Release::Drag(id, dx, dy) => {
                if let Some(id) = id {
                    let payload = json!({"character":self.args.character,"instance":self.bus.id,
                        "drag_id":id,"total_dx":dx,"total_dy":dy,"desktop_scale":scale});
                    let _ = self.bus.send(&format!("PEER_DRAG_END\t{payload}"), true);
                }
                self.position(true);
            }
            Release::Click => self.click(),
            Release::None => {}
        }
    }

    fn update_drag(&mut self) {
        let Some(role) = &mut self.role else { return };
        if role.on_cursor_moved_drag() {
            if let (Some(id), Some(drag)) = (&self.drag_start, role.active_drag()) {
                let payload = json!({"character": self.args.character, "instance": self.bus.id, "drag_id": id,
                    "total_dx": drag.total.0.round() as i32, "total_dy": drag.total.1.round() as i32,
                    "desktop_scale":drag.press_scale});
                let _ = self.bus.send(&format!("PEER_DRAG\t{payload}"), false);
            }
        }
    }

    fn current_mouth(&self) -> (f32, f32) {
        // Also expire the diagnostic state in headless mode. The timeout
        // covers abrupt publisher death and a lost final reset on the ring.
        if self.mouth_at.elapsed() > Duration::from_millis(750) {
            (0., 0.)
        } else {
            self.mouth
        }
    }

    fn handle(&mut self, line: &str) {
        let (command, raw) = line.split_once('\t').unwrap_or((line, ""));
        if command == "LIP" {
            // Avoid allocating a list of fields or parsing a character name
            // as JSON for each pose sent to the shared broadcast ring.
            let mut fields = raw.split('\t');
            if fields.next() == Some(self.args.character.as_str()) {
                let Some(open) = fields.next() else { return };
                let number = |s: &str| {
                    s.parse::<f32>()
                        .ok()
                        .filter(|v| v.is_finite())
                        .unwrap_or(0.)
                };
                self.mouth = (
                    number(open).clamp(0., 1.),
                    number(fields.next().unwrap_or("")).clamp(-1., 1.),
                );
                self.mouth_at = Instant::now();
            }
            return;
        }
        let mut fields = raw.split('\t');
        let first = fields.next().unwrap_or("");
        let payload: Value = if first.trim_start().starts_with(['{', '[']) {
            serde_json::from_str(first).unwrap_or(Value::Null)
        } else {
            Value::Null
        };
        match command {
            "NATIVE_MUSIC_SOURCE" => {
                self.music_source
                    .replace(payload["path"].as_str().map(PathBuf::from));
            }
            "SHUTDOWN" => self.shutdown = true,
            "SETTINGS" => {
                match payload {
                    Value::Object(mut changes) => {
                        // Shared-memory publishers cannot grant system pointer
                        // access. The owner invalidates this key by name only.
                        changes.remove("wayland_hyprland_global_pointer_allowed");
                        self.raw_config.extend(changes);
                    }
                    Value::Array(keys) => {
                        let saved = std::fs::read(&self.args.config).and_then(|bytes| {
                            serde_json::from_slice::<serde_json::Map<String, Value>>(&bytes)
                                .map_err(std::io::Error::from)
                        });
                        match saved {
                            Ok(mut saved) => {
                                for key in keys.iter().filter_map(Value::as_str) {
                                    if let Some(value) = saved.remove(key) {
                                        self.raw_config.insert(key.into(), value);
                                    } else {
                                        // External removal reverts the field, including consent.
                                        self.raw_config.remove(key);
                                    }
                                }
                            }
                            Err(error) => {
                                eprintln!("native settings reload failed: {error}");
                                return;
                            }
                        }
                    }
                    _ => return,
                }
                let (config, entry) = pet_config::project_role(
                    &self.raw_config,
                    &self.args.character,
                    &self.args.costume,
                    &self.args.path,
                    &self.args.assets_root,
                );
                let switching = self
                    .role
                    .as_ref()
                    .is_some_and(|r| r.entry.pet_mode != entry.pet_mode);
                if switching || (!self.config.drag_locked && config.drag_locked) {
                    self.release_left(true);
                }
                if switching {
                    self.position(true);
                }
                if let Some(role) = self.role.as_mut() {
                    let defaults_changed = role.entry.default_motion != entry.default_motion
                        || role.entry.default_expression != entry.default_expression;
                    if switching {
                        let cache = ModelCache::new(
                            self.args.root.join(".cache/neocari"),
                            self.args.root.join("models"),
                        );
                        if let Err(error) = role.swap_model(&entry, &cache, &config) {
                            self.emit(
                                "error",
                                json!({"message":format!("model switch failed: {error}")}),
                            );
                            return;
                        }
                    }
                    role.entry.default_motion = entry.default_motion.clone();
                    role.entry.default_expression = entry.default_expression.clone();
                    role.set_behavior_config(&config);
                    if defaults_changed {
                        for command in role.behavior.start(self.started.elapsed().as_secs_f64()) {
                            role.apply_external_command(&command);
                        }
                        if entry.default_expression.is_empty() {
                            role.model.clear_expression();
                        }
                    }
                    role.apply_display_settings(&config);
                    role.apply_obs_capture(config.obs_window_capture_compatible);
                    let _ = role.apply_scale(&config, role.window.scale_factor());
                }
                self.config = config;
                self.entry = entry;
                if switching {
                    self.expression_until = None;
                    self.emit("mode", json!({"pet_mode":self.entry.pet_mode}));
                    self.position(false);
                }
            }
            "ACTION" if !raw.is_empty() => match fields.next() {
                None => self.action(first),
                Some(tag) if first == self.args.character => self.action(tag),
                _ => {}
            },
            "PREVIEW_MOTION" if first == self.args.character => {
                let (Some(motion), Some(expression)) = (fields.next(), fields.next()) else {
                    return;
                };
                if let Some(role) = self.role.as_mut() {
                    if !motion.is_empty() {
                        role.model.play_motion(motion);
                        role.behavior
                            .note_triggered_motion(self.started.elapsed().as_secs_f64());
                    }
                    if !expression.is_empty() {
                        role.model.play_expression(expression);
                        self.expression_until = Some(Instant::now() + Duration::from_secs(3));
                    }
                }
            }
            "AI_EVENT" | "CHAT_EVENT" | "REMINDER_EVENT" | "EMOTION" | "POKE_USER"
                if payload.is_object() =>
            {
                let target = payload
                    .get("character")
                    .or_else(|| payload.get("target_character"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if !target.is_empty() && target != self.args.character {
                    return;
                }
                if command == "AI_EVENT"
                    && self
                        .raw_config
                        .get("ai_event_overlay_enabled")
                        .and_then(Value::as_bool)
                        == Some(false)
                {
                    return;
                }
                let action = payload["action"].as_str().unwrap_or_else(|| {
                    match payload["state"].as_str().unwrap_or("") {
                        "thinking" | "tool" => "thinking",
                        "error" => "surprised",
                        "done" => "smile",
                        _ => "",
                    }
                });
                if !action.is_empty() {
                    self.action(action);
                }
                if command == "EMOTION" && self.config.emotion_behavior_enabled {
                    if let Some(role) = self.role.as_mut() {
                        let mut rng = pet_util::Rng::from_entropy();
                        if let Some(tags) = payload["expression_tags"].as_array() {
                            for tag in tags.iter().filter_map(Value::as_str) {
                                let expression = pet_input::resolve_expression_by_tag(
                                    tag,
                                    role.expression_names(),
                                    &role.character,
                                );
                                if !expression.is_empty() && role.model.play_expression(&expression)
                                {
                                    self.expression_until = Some(
                                        Instant::now()
                                            + Duration::from_millis(
                                                2600 + payload["intensity"]
                                                    .as_u64()
                                                    .unwrap_or(60)
                                                    .clamp(20, 100)
                                                    * 38,
                                            ),
                                    );
                                    break;
                                }
                            }
                        }
                        if let Some(tags) = payload["motion_tags"].as_array() {
                            for tag in tags.iter().filter_map(Value::as_str) {
                                let motion = pet_input::resolve_motion_by_tag(
                                    tag,
                                    role.motion_names(),
                                    &role.character,
                                    &mut rng,
                                );
                                if !motion.is_empty() && role.model.play_motion(&motion) {
                                    role.behavior.note_triggered_motion(
                                        self.started.elapsed().as_secs_f64(),
                                    );
                                    break;
                                }
                            }
                        }
                    }
                    let kind = match payload["window"]
                        .as_str()
                        .or_else(|| payload["kind"].as_str())
                        .unwrap_or("")
                    {
                        "forward" => WindowMotionKind::Forward,
                        "back" => WindowMotionKind::Back,
                        "hop" => WindowMotionKind::Hop,
                        "wobble" => WindowMotionKind::Wobble,
                        "settle" => WindowMotionKind::Settle,
                        _ => WindowMotionKind::Shake,
                    };
                    if let Some(role) = self.role.as_mut() {
                        role.trigger_window_motion(
                            kind,
                            payload["intensity"].as_u64().unwrap_or(60).clamp(20, 100) as u8,
                            self.started.elapsed().as_secs_f64(),
                        );
                    }
                }
            }
            "PEER_POS" => {
                if let (Some(x), Some(y)) = (payload["x"].as_f64(), payload["y"].as_f64()) {
                    let w = payload["w"].as_f64().unwrap_or(0.0);
                    let h = payload["h"].as_f64().unwrap_or(0.0);
                    let key = if cfg!(target_os = "macos") {
                        "scale"
                    } else {
                        "wayland_scale"
                    };
                    let peer_scale = payload[key].as_f64().filter(|s| *s > 0.);
                    let ratio = peer_scale
                        .and_then(|scale| {
                            self.role.as_ref().map(|role| role.desktop_scale() / scale)
                        })
                        .unwrap_or(1.);
                    if let Some(peer) = self.peer(&payload) {
                        peer.center = Some((
                            ((x + w * 0.5) * ratio) as f32,
                            ((y + h * 0.5) * ratio) as f32,
                        ));
                    }
                }
            }
            "PEER_OFFLINE" => {
                if let Some(c) = payload["character"].as_str() {
                    let instance = payload["instance"].as_str().filter(|id| !id.is_empty());
                    self.peers.retain(|id, peer| {
                        peer.character != c || instance.is_some_and(|i| i != id)
                    });
                }
            }
            "PEER_DRAG" | "PEER_DRAG_END" if self.config.move_all_roles_together => {
                self.peer_drag(&payload, command == "PEER_DRAG_END")
            }
            "NATIVE_CONTROL"
                if payload["character"] == self.args.character
                    && (payload["instance"].is_null()
                        || payload["instance"] == ""
                        || payload["instance"] == self.bus.id) =>
            {
                match payload["command"].as_str().unwrap_or("") {
                    "motion" => { if let Some(role) = self.role.as_mut() { role.play_menu_motion(self.started.elapsed().as_secs_f64()); } }
                    "action" => { if let Some(action) = payload["action"].as_str() { self.action(action); } }
                    "expression" => { if let Some(role) = self.role.as_mut() { role.model.play_expression(payload["expression"].as_str().unwrap_or("")); } }
                    "position" => { if let Some(role) = self.role.as_mut() { role.set_position(payload["x"].as_i64().unwrap_or(0) as i32, payload["y"].as_i64().unwrap_or(0) as i32); } self.position(true); }
                    "visibility" => { if let Some(role) = self.role.as_mut() { role.set_hidden(!payload["visible"].as_bool().unwrap_or(true)); } }
                    "reset" => { if let Some(role) = self.role.as_mut() { role.place_apart(&[]); } self.position(true); }
                    "shutdown" => self.shutdown = true,
                    "status" => self.emit("status", json!({"backend":"neocari", "fps":self.config.fps, "opacity":self.config.opacity, "mouth":self.current_mouth(), "models":self.config.models,
                        "music_scale":self.role.as_ref().map_or(1.0, role::Role::music_scale),
                        "music_active":self.role.as_ref().is_some_and(|r| r.music_active(&self.config))})),
                    "snapshot" => {
                        if let (Some(role), Some(path)) = (self.role.as_mut(), payload["path"].as_str()) {
                            let (width, height) = role.size();
                            let factor = (1024.0 / width.max(height) as f32).min(1.0);
                            let (width, height) = ((width as f32 * factor).max(1.0) as u32, (height as f32 * factor).max(1.0) as u32);
                            match role.capture_rgba(width, height)
                                .map_err(|e| e.to_string()).and_then(|rgba| image::save_buffer(path, &rgba, width, height, image::ColorType::Rgba8).map_err(|e| e.to_string())) {
                                Ok(()) => self.emit("snapshot", json!({"path":path})),
                                Err(error) => eprintln!("frame capture failed: {error}"),
                            }
                        }
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }

    fn peer(&mut self, data: &Value) -> Option<&mut Peer> {
        let character = data["character"].as_str().filter(|c| !c.is_empty())?;
        let instance = match data["instance"].as_str().filter(|id| !id.is_empty()) {
            Some(id) if id != self.bus.id => id,
            // Pre-router recordings and test tools may only identify the role.
            None if character != self.args.character => character,
            _ => return None,
        };
        if !self.peers.contains_key(instance) {
            self.peers.insert(
                instance.into(),
                Peer {
                    character: character.into(),
                    ..Default::default()
                },
            );
        }
        self.peers
            .get_mut(instance)
            .filter(|p| p.character == character)
    }

    fn peer_drag(&mut self, data: &Value, finished: bool) {
        let Some(id) = data["drag_id"].as_str().filter(|id| !id.is_empty()) else {
            return;
        };
        let [Some(dx), Some(dy)] =
            ["total_dx", "total_dy"].map(|k| data[k].as_i64().and_then(|n| i32::try_from(n).ok()))
        else {
            return;
        };
        let ratio = match data.get("desktop_scale") {
            Some(value) => {
                let Some(scale) = value.as_f64().filter(|s| *s > 0.) else {
                    return;
                };
                self.role.as_ref().map_or(1., role::Role::desktop_scale) / scale
            }
            None => 1., // Legacy senders used receiver pixels.
        };
        let Some([dx, dy]) = self
            .peer(data)
            .and_then(|p| p.drag.advance(id, [dx, dy], finished, ratio))
        else {
            return;
        };
        if let Some(role) = self.role.as_mut() {
            if let Some((x, y, ..)) = role.window_rect() {
                role.set_position(x.saturating_add(dx), y.saturating_add(dy));
            }
        }
        if finished {
            self.position(true);
        }
    }

    fn click(&mut self) {
        let now = self.started.elapsed().as_secs_f64();
        let Some(role) = self.role.as_mut() else {
            return;
        };
        let Some(cursor) = role.cursor_local() else {
            return;
        };
        if !role.hit_test(
            cursor,
            self.config.live2d_hit_alpha_threshold,
            (now * 1000.0) as u64,
        ) {
            return;
        }
        if self.last_click.elapsed() < Duration::from_millis(350) {
            self.emit("double_click", json!({}));
            self.last_click = Instant::now() - Duration::from_secs(1);
            return;
        }
        self.last_click = Instant::now();
        let region = role.region_at(cursor);
        role.on_click(region, now);
        self.last_interaction = Instant::now();
        self.emit(
            "clicked",
            json!({"region":region.key(), "x":cursor.0, "y":cursor.1}),
        );
    }

    fn stop(&mut self, event_loop: &ActiveEventLoop) {
        // winit can call about_to_wait again while draining the exit request.
        // Persist placement and unregister only once for the session.
        if std::mem::replace(&mut self.stopped, true) {
            return;
        }
        self.position(true);
        let _ = self
            .bus
            .send(&format!("UNREGISTER\tPET\t{}", self.args.character), true);
        event_loop.exit();
    }
}

impl ApplicationHandler for App {
    fn resumed(&mut self, event_loop: &ActiveEventLoop) {
        if self.args.headless {
            self.emit("ready", json!({"backend":"neocari", "headless":true}));
            return;
        }
        if self.role.is_some() {
            return;
        }
        let cache = ModelCache::new(
            self.args.root.join(".cache/neocari"),
            self.args.root.join("models"),
        );
        let paths = Paths::with_root(&self.args.assets_root);
        let create = |entry: &ModelEntry, config: &Config| {
            role::Role::create(event_loop, entry, config, &paths, &cache, None)
        };
        let mut result = create(&self.entry, &self.config);
        if let Err(role::RoleError::Model(error)) = &result {
            if self.entry.pet_mode == pet_config::PetMode::Pixel {
                self.emit(
                    "error",
                    json!({"message":format!("pixel pet unavailable, loading costume: {error}")}),
                );
                self.entry.pet_mode = pet_config::PetMode::Live2d;
                self.config.models = vec![self.entry.clone()];
                result = create(&self.entry, &self.config);
            }
        }
        match result {
            Ok(mut role) => {
                if self.entry.active_placement().is_unset() && self.args.index > 0 {
                    let offset = i32::try_from(self.args.index)
                        .unwrap_or(i32::MAX)
                        .saturating_mul(36);
                    role.set_position(
                        role.base_position.0.saturating_sub(offset),
                        role.base_position.1.saturating_sub(offset),
                    );
                    role.record_placement();
                }
                self.role = Some(role);
                // App::new registered this instance before loading the model.
                // Reuse its pending geometry slot on the reliable lane.
                self.emit(
                    "ready",
                    json!({"backend":"neocari","pet_mode":self.entry.pet_mode}),
                );
                self.position(false);
            }
            Err(error) => {
                self.fatal = Some(error.to_string());
                self.emit("error", json!({"message":error.to_string()}));
                self.stop(event_loop);
            }
        }
    }

    fn window_event(
        &mut self,
        event_loop: &ActiveEventLoop,
        window_id: WindowId,
        event: WindowEvent,
    ) {
        if self.stopped {
            return;
        }
        let Some(role) = self.role.as_mut().filter(|r| r.window.id() == window_id) else {
            return;
        };
        let now_ms = self.started.elapsed().as_millis() as u64;
        match event {
            WindowEvent::CloseRequested => {
                self.shutdown = true;
                self.stop(event_loop);
            }
            WindowEvent::RedrawRequested => {
                role.render();
            }
            WindowEvent::Resized(size) => role.renderer.resize(size, role.window.scale_factor()),
            WindowEvent::ScaleFactorChanged { scale_factor, .. } => {
                let _ = role.apply_scale(&self.config, scale_factor);
            }
            WindowEvent::CursorLeft { .. } => role.set_cursor(None),
            WindowEvent::CursorMoved { position, .. } => {
                let cursor = (position.x as f32, position.y as f32);
                role.set_cursor(Some(cursor));
                self.update_drag();
            }
            WindowEvent::MouseInput {
                state,
                button: MouseButton::Left,
                ..
            } => {
                if state == ElementState::Pressed {
                    if let Some(cursor) = role.cursor_local() {
                        self.pressed = role.on_left_press(cursor, &self.config, now_ms);
                        self.drag_start = role
                            .active_drag()
                            .map(|_| format!("{}-{now_ms}", self.bus.id));
                    }
                } else {
                    self.release_left(false);
                }
            }
            WindowEvent::MouseInput {
                state: ElementState::Released,
                button: MouseButton::Right,
                ..
            } => {
                let cursor = role.cursor_local();
                #[cfg(windows)]
                let cursor = self.release_point.resolve(&role.window, cursor);
                if let Some(cursor) = cursor {
                    if role.hit_test(cursor, self.config.live2d_hit_alpha_threshold, now_ms) {
                        if let Some(position) = role.context_menu_position(cursor) {
                            tracing::debug!("context menu requested");
                            self.emit("context_menu", position);
                        } else {
                            tracing::debug!("context menu ignored without desktop anchor");
                        }
                    } else {
                        tracing::debug!("context menu outside model");
                    }
                } else {
                    tracing::debug!("context menu ignored after cursor left");
                }
            }
            WindowEvent::Focused(false) if self.pressed => self.release_left(true),
            _ => {}
        }
        self.report_state();
    }

    fn about_to_wait(&mut self, event_loop: &ActiveEventLoop) {
        if self.stopped {
            return;
        }
        #[cfg(target_os = "linux")]
        if let Some(role) = self.role.as_mut().filter(|role| role.wayland.is_some()) {
            role.poll_wayland(&self.config, self.args.index);
            // Pointer samples and winit motion arrive on independent connections.
            // Consume the final sample even if no further local motion arrives.
            self.update_drag();
        }
        match self.bus.read() {
            Ok(lines) => {
                for line in lines {
                    self.handle(&line);
                }
            }
            Err(error) => {
                self.fatal = Some(format!("IPC disconnected: {error}"));
                self.shutdown = true;
            }
        }
        if self.shutdown
            || self
                .args
                .exit_after
                .is_some_and(|s| self.started.elapsed().as_secs_f64() >= s)
        {
            self.stop(event_loop);
            return;
        }
        if self.last_heartbeat.elapsed() >= Duration::from_secs(1) {
            let exited = self.owner.as_ref().map_or(Ok(false), owner::Owner::exited);
            if !matches!(exited, Ok(false)) {
                match exited {
                    Ok(_) => {
                        if let Err(error) = owner::recover(&self.args, self.started.elapsed()) {
                            self.fatal = Some(format!("could not restart main process: {error}"));
                        }
                    }
                    Err(error) => self.fatal = Some(format!("failed to monitor parent: {error}")),
                }
                self.shutdown = true;
                self.stop(event_loop);
                return;
            }
            let _ = self.bus.register(&self.args.character);
            self.reported_state = None;
            self.report_state();
            self.last_heartbeat = Instant::now();
        }
        let budget = Duration::from_secs_f64(1.0 / self.config.fps as f64);
        if self.last_frame.elapsed() >= budget {
            let music_dt = self.last_frame.elapsed().as_secs_f64().min(0.1);
            let dt = music_dt as f32;
            self.last_frame = Instant::now();
            let mut hover_change = None;
            let mut music_change = None;
            let mouth = self.current_mouth();
            if let Some(role) = self.role.as_mut() {
                if self.expression_until.is_some_and(|at| Instant::now() >= at) {
                    if role.entry.default_expression.is_empty() {
                        role.model.clear_expression();
                    } else {
                        role.model.play_expression(&role.entry.default_expression);
                    }
                    self.expression_until = None;
                }
                let center = role.center();
                let peer = self
                    .peers
                    .values()
                    .filter_map(|p| p.center.as_ref())
                    .min_by(|a, b| {
                        let dist =
                            |p: &&(f32, f32)| (p.0 - center.0).powi(2) + (p.1 - center.1).powi(2);
                        dist(a).total_cmp(&dist(b))
                    })
                    .copied();
                role.tick_behavior(
                    self.started.elapsed().as_secs_f64(),
                    dt,
                    self.last_interaction.elapsed().as_secs_f64(),
                    peer,
                    center,
                );
                let active = role.music_active(&self.config);
                let peak = self.music_source.level(active);
                role.tick_music(active, peak, music_dt);
                if self.music_active != Some(active) {
                    self.music_active = Some(active);
                    music_change = Some(active);
                }
                role.model.set_lip_sync(mouth.0, mouth.1);
                role.advance_model(dt);
                role.poll_passthrough(&self.config, self.started.elapsed().as_millis() as u64);
                hover_change = role.take_hover_change();
                role.guard_topmost(self.config.game_topmost);
                role.request_redraw();
                if role.renderer.is_fused() {
                    self.fatal = Some("GPU rendering stopped after repeated draw failures".into());
                    self.shutdown = true;
                }
            }
            if let Some(inside) = hover_change {
                self.emit("hover", json!({ "inside": inside }));
            }
            if let Some(active) = music_change {
                self.emit("music_active", json!({"active":active}));
            }
        }
        self.report_state();
        if self.last_position.elapsed() >= Duration::from_millis(250) {
            self.position(false);
            self.last_position = Instant::now();
        }
        event_loop.set_control_flow(ControlFlow::WaitUntil(
            (self.last_frame + budget).min(Instant::now() + Duration::from_millis(30)),
        ));
    }
}

fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "warn".into()),
        )
        .with_writer(std::io::stderr)
        .init();
    let result = (|| -> Result<(), Box<dyn std::error::Error>> {
        let command: Vec<String> = std::env::args().collect();
        if command.get(1).is_some_and(|arg| arg == "--music-service") {
            let path = command.get(2).ok_or("missing music mapping path")?;
            return music_service::run(
                std::path::Path::new(path),
                command.iter().any(|s| s == "--music-metrics"),
            );
        }
        if command.get(1).is_some_and(|arg| arg == "--render-preview") {
            let path = command.get(2).ok_or("missing preview model")?;
            let option = |flag: &str| {
                command
                    .iter()
                    .position(|arg| arg == flag)
                    .and_then(|index| command.get(index + 1))
            };
            let output = option("--output").ok_or("missing preview output")?;
            let quality = option("--quality")
                .map(|value| Live2dQuality::parse(value))
                .unwrap_or_default();
            let root = PathBuf::from(option("--root").map(String::as_str).unwrap_or("."));
            let cache = ModelCache::new(root.join(".cache/neocari"), root.join("models"));
            let resolved = cache.resolve(path)?;
            let mut model = pet_live2d::ModelHandle::load(&resolved.model_path)?;
            if let Some(motion) = option("--motion") {
                if !model.play_motion(motion) {
                    return Err(format!("unknown motion: {motion}").into());
                }
            }
            // Re LIVE exports use a rigging pose (arms raised) before a motion runs.
            if option("--motion").is_none()
                && model.info().default_motion_group() == Some("Normal1")
                && model.play_rest_motion("Normal1")
            {
                for _ in 0..72 {
                    model.update(1.0 / 120.0);
                }
            }
            if let Some(time) = option("--time") {
                let time: f32 = time.parse()?;
                if !time.is_finite() || !(0.0..=600.0).contains(&time) {
                    return Err("preview time must be 0..600 seconds".into());
                }
                for _ in 0..(time * 120.0).round() as usize {
                    model.update(1.0 / 120.0);
                }
            }
            if let pet_live2d::ModelHandle::Sprite(sprite) = &mut model {
                sprite.update(0.);
                let frame = sprite.displayed;
                let rgba = pet_render::render_pixel_preview(
                    &sprite.textures()[0],
                    frame,
                    frame.width,
                    frame.height,
                )?;
                image::save_buffer(
                    output,
                    &rgba,
                    frame.width,
                    frame.height,
                    image::ColorType::Rgba8,
                )?;
                return Ok(());
            }
            let bounds = pet_window::content_size(model.meshes()).ok_or("model has no bounds")?;
            let matrix = pet_window::fit_matrix(bounds, 0.95, model.flips_y());
            let width = (720.0 * bounds.aspect()).clamp(1.0, 2048.0) as u32;
            let rgba = if let Some(vrm) = model.vrm() {
                pet_render::render_vrm_preview_with_quality(vrm, matrix, width, 720, quality)?
            } else {
                pet_render::render_preview_with_quality(
                    model.meshes(),
                    model.textures(),
                    matrix,
                    width,
                    720,
                    quality,
                )?
            };
            image::save_buffer(output, &rgba, width, 720, image::ColorType::Rgba8)?;
            return Ok(());
        }
        let args = Args::parse().map_err(std::io::Error::other)?;
        let mut app = App::new(args)?;
        let mut builder = EventLoop::builder();
        #[cfg(windows)]
        app.release_point.install(&mut builder);
        #[cfg(target_os = "linux")]
        {
            if pet_window::is_wayland_session() {
                use winit::platform::wayland::EventLoopBuilderExtWayland;
                builder.with_wayland();
            }
        }
        #[cfg(target_os = "macos")]
        {
            use winit::platform::macos::{ActivationPolicy, EventLoopBuilderExtMacOS};
            builder.with_activation_policy(ActivationPolicy::Accessory);
        }
        builder.build()?.run_app(&mut app)?;
        if let Some(error) = app.fatal {
            return Err(error.into());
        }
        Ok(())
    })();
    if let Err(error) = result {
        eprintln!("Neocari pet backend: {error}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod release_tests {
    use super::*;

    #[test]
    fn focus_loss_completes_moved_drag_once_without_clicking() {
        for lost_focus in [true, false] {
            let mut start = Some("session".into());
            let mut pressed = true;
            assert_eq!(
                finish_press(&mut pressed, &mut start, true, (4.8, -1.8), lost_focus),
                Release::Drag(Some("session".into()), 5, -2)
            );
            assert_eq!(
                finish_press(&mut pressed, &mut start, false, (0., 0.), false),
                Release::None
            );
        }
        assert_eq!(
            finish_press(&mut true, &mut None, false, (0., 0.), true),
            Release::None
        );
    }

    #[test]
    fn drag_end_ignores_stale_samples_and_releases_the_next_drag() {
        let mut drag = Drag::default();
        assert_eq!(drag.advance("a", [10, 30], false, 1.), Some([10, 30]));
        assert_eq!(drag.advance("a", [-4, 32], true, 1.), Some([-14, 2]));
        assert_eq!(drag.advance("a", [5, 31], false, 1.), None);
        assert_eq!(drag.advance("a", [-4, 32], true, 1.), None);
        assert_eq!(drag.advance("b", [100, -5], false, 1.), Some([100, -5]));
        assert_eq!(drag.advance("a", [5, 1], false, 1.), None);
        assert_eq!(drag.advance("a", [-4, 32], true, 1.), None);
        assert_eq!(drag.advance("b", [105, -9], true, 1.), Some([5, -4]));
    }

    #[test]
    fn an_unseen_coalesced_tail_does_not_interrupt_the_active_drag() {
        let mut drag = Drag::default();
        assert_eq!(drag.advance("b", [3, 8], false, 1.), Some([3, 8]));
        assert_eq!(drag.advance("a", [9, 6], true, 1.), Some([9, 6]));
        assert_eq!(drag.advance("b", [5, 3], false, 1.), Some([2, -5]));
        assert_eq!(drag.advance("a", [4, 6], false, 1.), None);
        assert_eq!(drag.advance("b", [5, 3], true, 1.), Some([0, 0]));
    }

    #[test]
    fn mixed_dpi_gestures_round_cumulative_coordinates_and_accept_one_late_end() {
        let mut drag = Drag::default();
        assert_eq!(drag.advance("a", [1, -1], false, 1.5), Some([2, -2]));
        assert_eq!(drag.advance("a", [2, -2], false, 1.5), Some([1, -1]));
        assert_eq!(drag.advance("b", [10, 10], false, 2.), Some([20, 20]));
        assert_eq!(drag.advance("a", [3, -3], false, 1.5), None);
        assert_eq!(drag.advance("a", [4, -4], true, 1.5), Some([3, -3]));
        assert_eq!(drag.advance("a", [4, -4], true, 1.5), None);
        assert_eq!(drag.advance("b", [14, 14], true, 1.), Some([4, 4]));
        let extremes = [i32::MIN, i32::MAX];
        assert_eq!(drag.advance("c", extremes, false, 1.), Some(extremes));
        let opposite = [i32::MAX, i32::MIN];
        assert_eq!(drag.advance("c", opposite, true, 1.), Some(opposite));
        for n in 0..256 {
            assert!(drag.advance(&n.to_string(), [1, 1], true, 1.).is_some());
        }
        assert_eq!(drag.recent.len(), 32);
    }

    #[test]
    fn invalid_peer_drag_cannot_consume_a_valid_gesture_or_move_the_peer() {
        let temp = tempfile::tempdir().unwrap();
        let (mut app, _queues) = headless(&temp);
        let valid = json!({"character":"other","instance":"peer","drag_id":"a",
            "total_dx":12,"total_dy":6,"desktop_scale":2});
        for (key, bad) in [
            ("total_dx", json!(i64::MAX)),
            ("total_dy", json!(-0.75)),
            ("desktop_scale", json!(0)),
            ("drag_id", json!("")),
        ] {
            let mut invalid = valid.clone();
            invalid[key] = bad;
            app.peer_drag(&invalid, true);
            assert!(app.peers.is_empty());
        }
        app.peer_drag(&valid, true);
        let drag = &app.peers["peer"].drag;
        assert_eq!(drag.recent.front().unwrap().total, [12, 6]);
        assert!(drag.recent.front().unwrap().finished);
    }

    fn headless(temp: &tempfile::TempDir) -> (App, [pet_ipc::Queue; 4]) {
        let root = temp.path();
        let config = root.join("config.json");
        std::fs::write(&config, "{}").unwrap();
        let paths = ["in", "reliable", "broadcast", "control"].map(|s| root.join(s));
        let queues = paths
            .each_ref()
            .map(|p| pet_ipc::Queue::create(p, 4, 65536).unwrap());
        let app = App::new(Args {
            character: "test".into(),
            costume: "one".into(),
            path: "test.moc3".into(),
            config,
            root: root.into(),
            assets_root: root.into(),
            parent: 0,
            headless: true,
            exit_after: None,
            index: 0,
            restart: None,
            queues: paths.iter().map(|p| p.to_str().unwrap().into()).collect(),
        })
        .unwrap();
        (app, queues)
    }

    #[test]
    fn same_character_instances_have_independent_positions_and_controls() {
        let temp = tempfile::tempdir().unwrap();
        let (mut app, _queues) = headless(&temp);
        let own = app.bus.id.clone();
        for (sender, x) in [("a", 10), ("b", 20), (own.as_str(), 30), ("a", 50)] {
            app.handle(&format!(
                "PEER_POS\t{}",
                json!({
                    "character":"test","instance":sender,"x":x,"y":-10,"w":80,"h":64
                })
            ));
        }
        assert_eq!(app.peers.len(), 2);
        assert_eq!(app.peers["a"].center, Some((90., 22.)));
        assert_eq!(app.peers["b"].center, Some((60., 22.)));
        app.handle("PEER_OFFLINE\t{\"character\":\"test\",\"instance\":\"a\"}");
        assert!(!app.peers.contains_key("a"));
        assert!(app.peers.contains_key("b"));
        app.handle("PEER_OFFLINE\t{\"character\":\"test\"}");
        assert!(app.peers.is_empty());
        app.handle(
            "NATIVE_CONTROL\t{\"character\":\"test\",\"command\":\"shutdown\",\"instance\":\"b\"}",
        );
        assert!(!app.shutdown);
        app.handle(&format!(
            "NATIVE_CONTROL\t{}",
            json!({
                "character":"test","instance":app.bus.id,"command":"shutdown"
            })
        ));
        assert!(app.shutdown);
    }

    #[test]
    fn late_pose_cannot_hold_a_headless_or_rendered_mouth_open() {
        let temp = tempfile::tempdir().unwrap();
        let (mut app, _queues) = headless(&temp);
        app.handle("LIP\ttest\t1.4\t-0.25");
        app.handle("LIP\tother\t0.4\t0.6");
        assert_eq!(app.current_mouth(), (1., -0.25));
        app.mouth_at -= Duration::from_secs(1);
        assert_eq!(app.current_mouth(), (0., 0.));
        app.handle("LIP\ttest\tNaN\tinf");
        assert_eq!(app.current_mouth(), (0., 0.));
        app.handle("LIP\ttest\t0.4\t2.");
        assert_eq!(app.current_mouth(), (0.4, 1.));
        app.handle("LIP\ttest\t0\t0");
        assert_eq!(app.current_mouth(), (0., 0.));
    }

    #[test]
    fn pointer_consent_requires_a_persisted_decision_and_can_be_revoked() {
        let temp = tempfile::tempdir().unwrap();
        let (mut app, _queues) = headless(&temp);
        let key = "wayland_hyprland_global_pointer_allowed";
        app.handle(&format!("SETTINGS\t{}", json!({(key):true})));
        assert!(!app.config.wayland_hyprland_global_pointer_allowed);
        for (value, allowed) in [
            (json!(true), true),
            (json!("true"), false),
            (json!(false), false),
            (json!(null), false),
            (json!(true), true),
        ] {
            std::fs::write(&app.args.config, json!({(key):value}).to_string()).unwrap();
            app.handle(&format!("SETTINGS\t{}", json!([key])));
            assert_eq!(app.config.wayland_hyprland_global_pointer_allowed, allowed);
        }
        std::fs::write(&app.args.config, "{}").unwrap();
        app.handle(&format!("SETTINGS\t{}", json!([key])));
        assert!(!app.config.wayland_hyprland_global_pointer_allowed);
    }

    #[test]
    fn committed_import_updates_running_role_from_bounded_control_slot() {
        let temp = tempfile::tempdir().unwrap();
        let (mut app, mut queues) = headless(&temp);
        let config = app.args.config.clone();
        assert!(!app.config.show_fps);
        let saved = json!({"llm_custom_system_prompt": "测试".repeat(20000), "show_fps": true,
            "chat_display_names": {"range": [i64::MIN, u64::MAX]},
            "model_action_settings": {"test\tone": {"default_expression": "微笑"}}});
        std::fs::write(&config, serde_json::to_vec(&saved).unwrap()).unwrap();
        let keys: Vec<_> = saved.as_object().unwrap().keys().collect();
        let line = format!("SETTINGS\t{}", json!(keys));
        let envelope = pet_ipc::Envelope {
            sender: "main".into(),
            line,
            reliable: true,
            ..Default::default()
        };
        queues[3]
            .publish(&serde_json::to_string(&envelope).unwrap())
            .unwrap();
        for line in app.bus.read().unwrap() {
            app.handle(&line);
        }
        assert!(app.config.show_fps);
        assert_eq!(app.entry.default_expression, "微笑");
        let range = &app.raw_config["chat_display_names"]["range"];
        assert_eq!(range[0].as_i64(), Some(i64::MIN));
        assert_eq!(range[1].as_u64(), Some(u64::MAX));
    }
}
