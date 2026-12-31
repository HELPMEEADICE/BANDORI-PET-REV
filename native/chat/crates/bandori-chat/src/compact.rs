//! One Rust process owns the independent compact views of every pet.
//! Slint and winit callbacks enqueue actions. Only the main timer mutates a
//! Bubble, so a native drag, focus change or resize cannot borrow it twice.
use crate::{
    dictation::Dictation,
    flag,
    presentation::{color, ViewData},
    string, Result,
};
use chat_core::{near_pet, Draft, Drafts, Target, Visibility};
use chat_host::{Args, Event, Host};
use chat_services::{CancelToken, ChatService, Conversation, ReplyEvent, SpeechInput, VoiceEvent};
use chat_ui::{
    slint::{
        self,
        winit_030::{winit::event::WindowEvent, EventResult, WinitWindowAccessor},
        CloseRequestResponse, ComponentHandle, LogicalSize, PhysicalPosition,
    },
    CompactWindow,
};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::mpsc::{self, Receiver, Sender, TryRecvError},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const WIDTH: i32 = 320;
const SPEECH_TTL: Duration = Duration::from_secs(18);
const FADE_OUT: Duration = Duration::from_millis(150);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Manual,
    Passive,
    Reply,
}

struct Output {
    geometry: [i32; 4],
    bounds: [i32; 4],
    scale: f64,
}

impl Output {
    fn from_parent(data: &Value) -> Option<Self> {
        Some(Self {
            geometry: serde_json::from_value(data["geometry"].clone()).ok()?,
            bounds: serde_json::from_value(data["bounds"].clone()).ok()?,
            scale: data["scale"].as_f64()?.clamp(0.5, 8.),
        })
    }

    fn contains_center(&self, [x, y, w, h]: [i32; 4]) -> bool {
        // Match QRect::center, including negative virtual desktop coordinates.
        let cx = (2 * x + w - 1) / 2;
        let cy = (2 * y + h - 1) / 2;
        let [left, top, width, height] = self.geometry;
        (left..left.saturating_add(width)).contains(&cx)
            && (top..top.saturating_add(height)).contains(&cy)
    }
}

struct Placement {
    pet: [i32; 4],
    outputs: Vec<Output>,
    offset: Option<[i32; 2]>,
    bounds: Option<[i32; 4]>,
    origin: [i32; 2],
    scale: f64,
    height: i32,
    dirty: bool,
}

impl Placement {
    fn new(pet: [i32; 4]) -> Self {
        Self {
            pet,
            outputs: Vec::new(),
            offset: None,
            bounds: None,
            origin: [0, 0],
            scale: 1.,
            height: 0,
            dirty: true,
        }
    }

    fn update(&mut self, data: &Value) {
        for (field, key) in self.pet.iter_mut().zip(["x", "y", "w", "h"]) {
            if let Some(n) = data[key].as_i64() {
                *field = n.clamp(-1_000_000, 1_000_000) as i32;
            }
        }
        self.bounds = serde_json::from_value(data["bounds"].clone()).ok();
        self.origin = serde_json::from_value(data["origin"].clone()).unwrap_or_default();
        self.scale = data["scale"].as_f64().unwrap_or(1.).clamp(0.5, 8.);
        if let Some(screens) = data["screens"].as_array() {
            self.outputs = screens.iter().filter_map(Output::from_parent).collect();
        }
        self.dirty = true;
    }

    // Only the private pipe supplies work areas and opens a bubble. Live
    // geometry comes straight from the corresponding native pet instance.
    fn follow(&mut self, instance: &str, data: &Value) {
        if instance.is_empty() || data["instance"] != instance {
            return;
        }
        let mut rect = [0; 4];
        for (field, key) in rect.iter_mut().zip(["x", "y", "w", "h"]) {
            let Some(n) = data[key].as_i64() else {
                return;
            };
            *field = n.clamp(-1_000_000, 1_000_000) as i32;
        }
        if rect[2] <= 0 || rect[3] <= 0 {
            return;
        }
        let (scale, origin) = if let Some(scale) = data["wayland_scale"].as_f64() {
            (scale, [0, 0])
        } else if let (Some(scale), Some(x), Some(y)) = (
            data["scale"].as_f64(),
            data["output_origin"][0].as_i64(),
            data["output_origin"][1].as_i64(),
        ) {
            (scale, [x, y])
        } else {
            (1., [0, 0])
        };
        if scale <= 0. {
            return;
        }
        for (i, value) in rect.iter_mut().enumerate() {
            let start = origin.get(i).copied().unwrap_or(0) as f64;
            *value = (start + ((f64::from(*value) - start) / scale).round_ties_even())
                .clamp(-1_000_000., 1_000_000.) as i32;
        }
        if self.pet == rect {
            return;
        }
        self.pet = rect;
        if let Some(output) = self
            .outputs
            .iter()
            .find(|m| m.contains_center(rect))
            .or_else(|| self.outputs.first())
        {
            self.bounds = Some(output.bounds);
            self.origin = [output.geometry[0], output.geometry[1]];
            self.scale = output.scale;
        }
        self.dirty = true;
    }

    // Qt's monitor origin is in physical coordinates on Windows. Only scale
    // displacements within the output to avoid jumps on mixed-DPI desktops.
    fn physical(&self, xy: [i32; 2]) -> [i32; 2] {
        std::array::from_fn(|i| {
            self.origin[i] + ((xy[i] - self.origin[i]) as f64 * self.scale).round() as i32
        })
    }
    fn moved(&mut self, xy: [i32; 2]) {
        self.offset = Some(std::array::from_fn(|i| {
            self.origin[i] + ((xy[i] - self.origin[i]) as f64 / self.scale).round() as i32
                - self.pet[i]
        }));
    }
    fn apply(&mut self, ui: &CompactWindow) {
        let height = ui.get_target_height().round().clamp(80., 512.) as i32;
        if self.height == height && !self.dirty {
            return;
        }
        self.dirty = false;
        let win = ui.window();
        if self.height != height {
            win.set_size(LogicalSize::new(WIDTH as f32, height as f32));
            self.height = height;
        }
        let [left, top, width, h] = self.bounds.unwrap_or_else(|| {
            win.with_winit_window(|raw| raw.current_monitor())
                .flatten()
                .map(|m| {
                    let p = m.position();
                    let size = m.size();
                    self.scale = m.scale_factor();
                    self.origin = [p.x, p.y];
                    [
                        p.x,
                        p.y,
                        (size.width as f64 / self.scale).round() as i32,
                        (size.height as f64 / self.scale).round() as i32,
                    ]
                })
                .unwrap_or([0, 0, 1920, 1080])
        });
        let delta = self
            .offset
            .unwrap_or([self.pet[2].div_euclid(2) - WIDTH / 2, -height - 8]);
        let logical = near_pet(
            self.pet,
            [WIDTH, height],
            [left + 8, top + 8, width - 17, h - 17],
            Some(delta),
        );
        let [x, y] = self.physical(logical);
        ui.set_tail((self.pet[0] + self.pet[2] / 2 - logical[0]) as f32);
        win.set_position(PhysicalPosition::new(x, y));
    }
}

fn timeout(cfg: &Value, mode: Mode) -> Option<Duration> {
    let secs = cfg["compact_ai_window_auto_hide_seconds"]
        .as_u64()
        .unwrap_or(8)
        .clamp(1, 600);
    match mode {
        Mode::Reply => Some(Duration::from_secs(secs.max(12))),
        Mode::Manual
            if flag(cfg, "compact_ai_window_enabled")
                && flag(cfg, "compact_ai_window_auto_hide") =>
        {
            Some(Duration::from_secs(secs))
        }
        _ => None,
    }
}

fn event_text(previous: &str, data: &Value, state: &str, label: &str) -> String {
    if matches!(state, "idle" | "clear") {
        return String::new();
    }
    let mode = string(&data["mode"]).trim().to_ascii_lowercase();
    let append =
        matches!(mode.as_str(), "append" | "append_raw") || (mode.is_empty() && state == "stream");
    let text = string(&data["text"]);
    let mut out = if append {
        previous.to_owned()
    } else {
        String::new()
    };
    if out.is_empty() && !mode.ends_with("_raw") {
        let source = string(&data["source"]);
        if !source.is_empty() {
            out.push_str(source);
            out.push_str(": ");
        }
        let title = string(&data["title"]);
        out.push_str(if title.is_empty() { label } else { title });
        if let Some(value) = data["progress"]
            .as_f64()
            .or_else(|| string(&data["progress"]).parse().ok())
        {
            let percent = if value <= 1. { value * 100. } else { value };
            out.push_str(&format!(
                " {}%",
                percent.round_ties_even().clamp(0., 100.) as i32
            ));
        }
        if !text.is_empty() && !out.is_empty() {
            out.push('\n')
        }
    }
    out.push_str(text);
    if let Some((start, _)) = out.char_indices().rev().nth(3999) {
        out.drain(..start);
    }
    out
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn eligible(
    data: &Value,
    instance: &str,
    user: &str,
    active: Option<&Conversation>,
    busy: bool,
) -> std::result::Result<(), &'static str> {
    if data["expires_ms"].as_u64().unwrap_or_default() <= now_ms() {
        return Err("timeout");
    }
    if busy {
        return Err("busy");
    }
    let current = active.and_then(|c| c.id.parse::<i64>().ok());
    if instance.is_empty()
        || data["instance"] != instance
        || data["user_key"] != user
        || data["conv_id"] != json!(current)
        || string(&data["text"]).trim().is_empty()
    {
        return Err("changed");
    }
    Ok(())
}

fn history(host: &mut Host, conv: &Conversation) {
    if let Ok(id) = conv.id.parse::<i64>() {
        let key = json!({"character":conv.key(),"user_key":conv.user_key,"conv_id":id});
        let _ = host.send(&format!("SCREEN_HISTORY\t{key}"));
    }
}

fn stream_speech(cfg: &Value) -> bool {
    let needs_translation = cfg["tts_translate_to_selected_language"] != false
        && !matches!(string(&cfg["tts_language"]), "" | "Chinese" | "zh" | "中文");
    flag(cfg, "tts_enabled") && cfg["tts_streaming"] != false && !needs_translation
}

struct ScreenLine {
    request: u64,
    conv: Conversation,
    text: String,
    tail: Option<i64>,
    pending: bool,
}

struct Turn {
    conv: Conversation,
    token: CancelToken,
    events: chat_services::ReplyEvents,
    submitted: String,
    output: String,
    speech: Option<SpeechInput>,
}

enum Action {
    Ui(String, String),
    Pointer(bool),
    Moved([i32; 2]),
    Scale,
    Close,
}

type Envelope = (String, u64, Action);

struct Bubble {
    ui: CompactWindow,
    character: String,
    instance: String,
    generation: u64,
    mode: Mode,
    placement: Placement,
    visibility: Visibility,
    pointer: bool,
    drag_until: Option<Instant>,
    hide_at: Option<Instant>,
    speech_until: Option<Instant>,
    clear_at: Option<Instant>,
    external_until: Option<Instant>,
    external_text: String,
    screen: Option<ScreenLine>,
    target: Target,
    drafts: Drafts,
    turn: Option<Turn>,
    voice: Option<(CancelToken, Receiver<VoiceEvent>)>,
    dictation: Option<Dictation>,
    reported: Option<(bool, bool, bool, bool)>,
}

impl Bubble {
    fn new(
        view: &ViewData,
        character: String,
        instance: String,
        generation: u64,
        tx: &Sender<Envelope>,
    ) -> Result<Self> {
        if character.is_empty() || character.contains(['\t', '\r', '\n']) {
            return Err("invalid compact character".into());
        }
        let ui = CompactWindow::new().map_err(|e| e.to_string())?;
        chat_ui::install_compact(&ui);
        ui.invoke_set_presented(false);
        let send = {
            let tx = tx.clone();
            let key = character.clone();
            move |a| {
                let _ = tx.send((key.clone(), generation, a));
            }
        };
        let emit = send.clone();
        let weak = ui.as_weak();
        ui.on_action(move |verb, payload| {
            emit(Action::Ui(verb.to_string(), payload.to_string()));
            if verb == "drag" {
                if let Some(ui) = weak.upgrade() {
                    crate::move_window(ui.window(), false)
                }
            }
        });
        let emit = send.clone();
        ui.window().on_close_requested(move || {
            emit(Action::Close);
            CloseRequestResponse::KeepWindowShown
        });
        ui.window().on_winit_window_event(move |_, event| {
            match event {
                WindowEvent::CursorEntered { .. } => send(Action::Pointer(true)),
                WindowEvent::CursorLeft { .. } => send(Action::Pointer(false)),
                WindowEvent::Moved(pos) => send(Action::Moved([pos.x, pos.y])),
                WindowEvent::ScaleFactorChanged { .. } => send(Action::Scale),
                _ => {}
            }
            EventResult::Propagate
        });
        let target = Target {
            user: view.svc.user_key().into(),
            key: character.clone(),
            conversation: view
                .svc
                .latest_private(&character)?
                .map(|c| c.id)
                .unwrap_or_default(),
        };
        let bubble = Self {
            ui,
            character,
            instance,
            generation,
            mode: Mode::Manual,
            placement: Placement::new(view.args.pet),
            visibility: Visibility::default(),
            pointer: false,
            drag_until: None,
            hide_at: None,
            speech_until: None,
            clear_at: None,
            external_until: None,
            external_text: String::new(),
            screen: None,
            target,
            drafts: Drafts::default(),
            turn: None,
            voice: None,
            dictation: None,
            reported: None,
        };
        bubble.theme(view);
        Ok(bubble)
    }

    fn theme(&self, view: &ViewData) {
        let cfg = &view.cfg;
        self.ui.set_mic_enabled(flag(cfg, "asr_enabled"));
        let accent = string(&cfg["compact_ai_window_background_color"]);
        let accent = if accent.is_empty() {
            string(&cfg["user_avatar_color"])
        } else {
            accent
        };
        self.ui.set_accent(color(accent, 0xe4004f));
        self.ui.set_ink(color(
            string(&cfg["compact_ai_window_text_color"]),
            0x24242a,
        ));
        let alpha = cfg["compact_ai_window_opacity"]
            .as_f64()
            .unwrap_or(44.)
            .round()
            .clamp(15., 100.) as u32;
        self.ui.set_alpha((alpha * 255 / 100) as f32 / 255.);
        self.ui.set_text_size(
            cfg["compact_ai_window_font_size"]
                .as_f64()
                .unwrap_or(12.)
                .round()
                .clamp(9., 22.) as f32,
        );
        self.ui
            .set_name(view.svc.display_name(&self.character).into());
        self.ui
            .set_placeholder(view.tr("CompactAIWindow.input_placeholder").into());
    }

    fn mode(&mut self, mode: Mode) {
        self.mode = mode;
        self.ui.set_speech(mode != Mode::Manual);
        self.ui.set_passive(mode == Mode::Passive);
        self.placement.dirty = true;
    }

    fn visible(&self) -> bool {
        self.ui.window().is_visible()
    }

    fn busy(&self) -> bool {
        self.turn.is_some()
            || self.voice.is_some()
            || self.dictation.is_some()
            || self.drag_until.is_some()
            || self.external_until.is_some()
            || (self.visible()
                && self.mode != Mode::Passive
                && self.ui.get_typing()
                && self
                    .ui
                    .window()
                    .with_winit_window(|w| w.has_focus())
                    .unwrap_or(false))
    }

    fn draft(&self) -> bool {
        !self.ui.get_draft().trim().is_empty()
    }

    fn activity(&mut self, view: &ViewData) {
        self.visibility
            .activity(Instant::now(), timeout(&view.cfg, self.mode));
        self.hide_at = None;
        self.ui.set_fade(1.);
    }

    fn reveal(&mut self, view: &ViewData) -> Result {
        self.activity(view);
        if self.mode == Mode::Manual {
            self.restore();
        }
        if !self.visible() {
            self.ui.show().map_err(|e| e.to_string())?;
            self.ui.invoke_set_presented(true);
            self.placement.dirty = true;
        }
        self.placement.apply(&self.ui);
        Ok(())
    }

    fn hide(&mut self) {
        self.cancel_dictation();
        let _ = self.ui.hide();
        self.ui.invoke_set_presented(false);
        self.hide_at = None;
        self.pointer = false;
        self.visibility.panel_hover(false);
        self.drag_until = None;
        if self.mode != Mode::Manual {
            self.park();
            self.mode(Mode::Manual);
            self.ui.set_answer("".into());
        }
        self.screen = None;
        self.speech_until = None;
    }

    fn park(&mut self) {
        if self.draft() {
            self.drafts.save(
                self.target.clone(),
                Draft {
                    body: self.ui.get_draft().to_string(),
                    attachments: Vec::new(),
                },
            );
        }
        self.ui.set_draft("".into());
    }
    fn restore(&mut self) {
        if !self.draft() {
            self.ui
                .set_draft(self.drafts.take(&self.target).body.into());
        }
    }

    fn invalidate(&mut self) {
        self.cancel_dictation();
        if self.mode != Mode::Manual {
            self.hide()
        } else if self.screen.is_some() {
            if self.screen.as_ref().is_some_and(|s| s.pending) {
                self.park()
            }
            self.ui.set_answer("".into());
            self.screen = None;
            self.speech_until = None;
        }
    }
    fn sync_target(&mut self, view: &ViewData) -> Result<bool> {
        let latest = view.svc.latest_private(&self.character)?;
        let mut next = Target {
            user: view.svc.user_key().into(),
            key: self.character.clone(),
            conversation: latest.map(|c| c.id).unwrap_or_default(),
        };
        // A failed write into a newly allocated conversation has no latest row yet.
        if next.user == self.target.user
            && next.conversation.is_empty()
            && self
                .screen
                .as_ref()
                .is_some_and(|s| s.pending && s.tail.is_none())
        {
            next.conversation = self.target.conversation.clone();
        }
        if next == self.target {
            return Ok(false);
        }
        self.park();
        self.stop();
        self.invalidate();
        self.ui.set_answer("".into());
        self.external_text.clear();
        self.target = next;
        if self.visible() && self.mode == Mode::Manual {
            self.restore();
        }
        Ok(true)
    }

    fn present(&mut self, view: &ViewData, data: &Value) -> Result<&'static str> {
        let cfg = view.svc.settings()?;
        if !flag(&cfg, "screen_awareness_enabled") {
            return Ok("changed");
        }
        let active = view.svc.latest_private(&self.character)?;
        if let Err(code) = eligible(
            data,
            &self.instance,
            view.svc.user_key(),
            active.as_ref(),
            self.busy() || self.draft(),
        ) {
            return Ok(code);
        }
        let conv = match active {
            Some(c) => c,
            None => view
                .svc
                .new_conversation(std::slice::from_ref(&self.character))?,
        };
        let tail = view.svc.history(&conv, None, 1)?.last().map(|m| m.id);
        if data["expires_ms"].as_u64().unwrap_or_default() <= now_ms() {
            return Ok("timeout");
        }
        self.target.conversation = conv.id.clone();
        self.target.user = conv.user_key.clone();
        if !self.visible() || !flag(&cfg, "compact_ai_window_enabled") {
            self.mode(Mode::Passive)
        }
        self.external_text.clear();
        self.clear_at = None;
        self.screen = Some(ScreenLine {
            request: data["request"].as_u64().ok_or("invalid request")?,
            conv,
            text: string(&data["text"]).to_owned(),
            tail,
            pending: true,
        });
        self.ui.set_answer(string(&data["text"]).into());
        if self.reveal(view).is_err() || !self.visible() {
            self.invalidate();
            return Ok("presentation_failed");
        }
        if data["expires_ms"].as_u64().unwrap_or_default() <= now_ms() {
            self.invalidate();
            return Ok("timeout");
        }
        self.speech_until = Some(Instant::now() + SPEECH_TTL);
        match self.commit_screen(view) {
            Ok(true) => Ok("presented"),
            Ok(false) => {
                self.invalidate();
                Ok("changed")
            }
            Err(_) => Ok("history_failed"),
        }
    }

    fn commit_screen(&mut self, view: &ViewData) -> Result<bool> {
        let Some(line) = self.screen.as_mut().filter(|s| s.pending) else {
            return Ok(true);
        };
        let saved =
            view.svc
                .save_screen_reply(&line.conv, &line.text, line.tail, line.tail.is_none())?;
        line.pending = !saved;
        Ok(saved)
    }

    fn reply(&mut self, view: &ViewData) -> Result {
        if self.mode != Mode::Passive {
            return Ok(());
        }
        let cfg = view.svc.settings()?;
        if self.sync_target(view)? {
            return Ok(());
        }
        self.mode(if flag(&cfg, "compact_ai_window_enabled") {
            Mode::Manual
        } else {
            Mode::Reply
        });
        self.speech_until = None;
        self.restore();
        self.reveal(view)?;
        self.ui.window().with_winit_window(|w| w.focus_window());
        self.ui.invoke_focus_editor();
        Ok(())
    }

    fn event(&mut self, view: &ViewData, data: &Value) {
        let raw = string(&data["state"]).trim().to_ascii_lowercase();
        let state = if raw.is_empty() {
            "stream"
        } else {
            raw.as_str()
        };
        let now = Instant::now();
        self.clear_at = None;
        self.external_until = matches!(state, "thinking" | "tool" | "stream")
            .then_some(now + Duration::from_secs(600));
        self.speech_until = None;
        self.screen = None;
        let key = format!("CompactAIWindow.state_{state}");
        let label = match state {
            "thinking" | "tool" | "stream" | "done" | "error" => view.tr(&key),
            _ => state,
        };
        self.external_text = event_text(&self.external_text, data, state, label);
        self.ui.set_answer(self.external_text.as_str().into());
        let ttl = data["ttl_ms"]
            .as_u64()
            .unwrap_or(if state == "done" { 4500 } else { 0 });
        if ttl > 0 {
            self.clear_at = Some(now + Duration::from_millis(ttl.min(86_400_000)))
        }
        self.activity(view);
    }

    fn stop(&mut self) {
        if let Some(turn) = self.turn.take() {
            turn.token.cancel();
        }
        self.stop_audio();
        self.ui.set_busy(false);
    }
    fn stop_audio(&mut self) {
        self.cancel_dictation();
        if let Some((token, _)) = self.voice.take() {
            token.cancel();
        }
        if let Some(turn) = self.turn.as_mut() {
            turn.speech = None;
        }
    }

    fn cancel_dictation(&mut self) {
        if self.dictation.take().is_some() {
            self.ui.set_voice(Default::default());
        }
    }

    fn voice(&mut self, view: &ViewData) -> Result {
        if let Some(active) = &mut self.dictation {
            active.finish(view);
            self.ui.set_voice(active.status());
        } else if self.visible()
            && self.mode != Mode::Passive
            && self.ui.get_mic_enabled()
            && self.turn.is_none()
            && !self.sync_target(view)?
        {
            self.stop_audio();
            self.ui.invoke_focus_editor();
            let active = Dictation::start(view, self.ui.get_draft());
            self.ui.set_voice(active.status());
            self.dictation = Some(active);
        }
        Ok(())
    }

    fn poll_dictation(&mut self, view: &ViewData, host: &mut Host) -> Result {
        let Some(active) = &mut self.dictation else {
            return Ok(());
        };
        let Some(result) = active.poll(view, &self.ui.get_draft(), true) else {
            self.ui.set_voice(active.status());
            return Ok(());
        };
        self.cancel_dictation();
        self.activity(view);
        let Some(insert) = result? else { return Ok(()) };
        if !self.visible() || self.turn.is_some() || self.sync_target(view)? {
            return Ok(());
        }
        self.ui.set_draft(insert.body.as_str().into());
        self.ui.invoke_place_cursor(insert.body.len() as i32);
        if insert.send {
            self.submit(view, host, insert.body)?;
        }
        Ok(())
    }

    fn submit(&mut self, view: &ViewData, host: &mut Host, draft: String) -> Result {
        let text = draft.trim();
        if text.is_empty() || self.ui.get_draft() != draft.as_str() {
            return Ok(());
        }
        match text.to_lowercase().as_str() {
            "@stop" | "/stop" | "@停止" | "/停止" | "@中断" | "/中断" | "@interrupt"
            | "/interrupt" => {
                self.stop();
                self.ui.set_draft("".into());
                self.ui
                    .set_answer(view.tr("CompactAIWindow.response_interrupted").into());
                return Ok(());
            }
            "@clear" => {
                self.ui.set_draft("".into());
                self.ui.set_answer("".into());
                self.external_text.clear();
                self.speech_until = None;
                self.screen = None;
                if let Some(t) = self.turn.as_mut() {
                    t.output.clear()
                }
                return Ok(());
            }
            _ => {}
        }
        if self.turn.is_some() {
            return Ok(());
        }
        let cfg = view.svc.settings()?;
        if self.sync_target(view)? {
            return Ok(());
        }
        if !text.starts_with(['@', '/'])
            && ["llm_api_url", "llm_api_key", "llm_model_id"]
                .iter()
                .any(|key| string(&cfg[key]).trim().is_empty())
        {
            return Err(view.tr("CompactAIWindow.llm_not_configured").to_owned());
        }
        if self.screen.as_ref().is_some_and(|s| s.pending) {
            match self.commit_screen(view) {
                Ok(true) => history(host, &self.screen.as_ref().unwrap().conv),
                Ok(false) => {
                    self.invalidate();
                    return Err(view.tr("ScreenRound.reply_failed").into());
                }
                Err(_) => return Err(view.tr("ScreenRound.reply_failed").into()),
            }
        }
        let conv = if let Some(line) = self.screen.take() {
            line.conv
        } else if self.target.conversation.is_empty() {
            view.svc
                .new_conversation(std::slice::from_ref(&self.character))?
        } else {
            Conversation {
                id: self.target.conversation.clone(),
                user_key: self.target.user.clone(),
                members: vec![self.character.clone()],
                ..Default::default()
            }
        };
        self.stop();
        self.speech_until = None;
        self.clear_at = None;
        self.external_until = None;
        self.external_text.clear();
        let (token, events) = view.svc.send_compact(&conv, text.into(), vec![]);
        self.turn = Some(Turn {
            conv,
            token,
            events,
            submitted: draft,
            output: String::new(),
            speech: None,
        });
        self.ui.set_draft("".into());
        self.ui.set_answer("...".into());
        self.ui.set_busy(true);
        self.activity(view);
        Ok(())
    }

    fn drain_turn(&mut self, view: &ViewData, host: &mut Host) {
        let Some(mut turn) = self.turn.take() else {
            return;
        };
        let mut dirty = false;
        for _ in 0..512 {
            let msg = match turn.events.try_recv() {
                Ok(msg) => msg,
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => {
                    ReplyEvent::Error(view.tr("CompactAIWindow.state_error").into())
                }
            };
            match msg {
                ReplyEvent::Poke { character, message } => {
                    if character == self.character {
                        let event = json!({
                            "character": character, "message": message,
                            "direction":"to_user", "source":"llm_tool",
                        });
                        let _ = host.send(&format!("POKE_USER\t{event}"));
                    }
                }
                ReplyEvent::Local { mut text, settings } => {
                    turn.submitted.clear();
                    if let Some(changed) = settings {
                        if let Err(warning) = changed.publish(|line| host.send(line)) {
                            if !text.is_empty() {
                                text.push('\n');
                            }
                            text.push_str(&warning);
                        }
                    }
                    self.ui.set_answer(text.into());
                }
                ReplyEvent::UserSaved(_) => {
                    turn.submitted.clear();
                    self.target.conversation = turn.conv.id.clone();
                    history(host, &turn.conv);
                }
                ReplyEvent::Started { .. } => turn.output.clear(),
                ReplyEvent::Delta { text, .. } => {
                    if !text.is_empty() {
                        turn.output.push_str(&text);
                        if turn.speech.is_none()
                            && stream_speech(&view.cfg)
                            && !text.trim().is_empty()
                        {
                            let (input, job) = view
                                .svc
                                .speak_with_lips(&self.character, host.lip_sink(&self.character));
                            self.voice = Some(job);
                            turn.speech = Some(input);
                        }
                        if let Some(input) = &turn.speech {
                            input.append(&text);
                        }
                        dirty = true;
                    }
                }
                ReplyEvent::AssistantSaved(message) => {
                    dirty = false;
                    history(host, &turn.conv);
                    self.ui.set_answer(message.content.as_str().into());
                    for action in message.tool_trace["actions"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                    {
                        if action
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
                        {
                            let _ = host.send(&format!("ACTION\t{}\t{action}", self.character));
                        }
                    }
                    if let Some(input) = turn.speech.take() {
                        input.finish_with_emotion(&message.content, message.speech_emotion());
                    } else if flag(&view.cfg, "tts_enabled") && !message.content.trim().is_empty() {
                        let (input, job) = view
                            .svc
                            .speak_with_lips(&self.character, host.lip_sink(&self.character));
                        input.finish_with_emotion(&message.content, message.speech_emotion());
                        self.voice = Some(job);
                    }
                }
                terminal => {
                    if !matches!(terminal, ReplyEvent::Done) {
                        self.stop_audio();
                    }
                    match terminal {
                        ReplyEvent::Cancelled => self
                            .ui
                            .set_answer(view.tr("CompactAIWindow.response_interrupted").into()),
                        ReplyEvent::Error(error) => {
                            if !self.draft() {
                                self.ui.set_draft(turn.submitted.into());
                            }
                            self.ui.set_answer(error.into());
                        }
                        _ => {}
                    }
                    self.activity(view);
                    self.ui.set_busy(false);
                    return;
                }
            }
        }
        if dirty {
            self.ui.set_answer(turn.output.as_str().into());
        }
        self.turn = Some(turn);
    }

    fn tick(&mut self, view: &ViewData, host: &mut Host) {
        self.drain_turn(view, host);
        if let Err(error) = self.poll_dictation(view, host) {
            self.ui.set_answer(error.into());
        }
        while let Some((_, rx)) = &self.voice {
            match rx.try_recv() {
                Ok(VoiceEvent::Done | VoiceEvent::Cancelled | VoiceEvent::Error(_))
                | Err(TryRecvError::Disconnected) => {
                    self.voice = None;
                    self.activity(view);
                    break;
                }
                Err(TryRecvError::Empty) => break,
                // A streamed reply may resume after a temporary queue drain.
                Ok(
                    VoiceEvent::Playing
                    | VoiceEvent::PlaybackIdle
                    | VoiceEvent::Mouth { .. }
                    | VoiceEvent::Device(_)
                    | VoiceEvent::Recording
                    | VoiceEvent::Transcribing
                    | VoiceEvent::Partial(_)
                    | VoiceEvent::Transcribed(_),
                ) => {}
            }
        }
        let now = Instant::now();
        if self.external_until.is_some_and(|t| now >= t) {
            self.external_until = None;
        }
        if self.clear_at.is_some_and(|t| now >= t) {
            self.clear_at = None;
            self.external_text.clear();
            self.ui.set_answer("".into());
        }
        if self.drag_until.is_some_and(|t| now >= t) {
            self.drag_until = None;
            self.placement.dirty = true;
        }
        let auto = timeout(&view.cfg, self.mode);
        if self.visibility.reveal_due(now)
            && auto.is_some()
            && view.cfg["compact_ai_window_show_on_hover"] != false
        {
            let _ = self.reveal(view);
        }
        let blocked = self.busy() || self.draft();
        if self.visible() {
            if self.drag_until.is_none() {
                self.placement.apply(&self.ui);
            }
            if self.speech_until.is_some_and(|t| now >= t) {
                if self.pointer {
                    self.speech_until = Some(now + SPEECH_TTL)
                } else if self.mode == Mode::Passive {
                    self.hide()
                } else {
                    self.speech_until = None;
                    if !blocked {
                        self.invalidate()
                    }
                    self.activity(view);
                }
            }
            if self.speech_until.is_none() && auto.is_some() {
                if blocked || self.pointer {
                    self.activity(view)
                } else if self.hide_at.is_some_and(|t| now >= t) {
                    self.hide()
                } else if self.hide_at.is_none() && self.visibility.hide_due(now, false) {
                    self.ui.set_fade(0.);
                    self.hide_at = Some(now + FADE_OUT);
                }
            }
        }
        let state = (
            self.visible(),
            self.busy(),
            self.draft(),
            !self.drafts.is_empty(),
        );
        if self.reported != Some(state) {
            let data = json!({
                "visible": state.0, "busy": state.1,
                "draft": state.2, "parked": state.3, "instance": self.instance,
            });
            if host.compact_reply(&self.character, "state", data).is_ok() {
                self.reported = Some(state);
            }
        }
    }

    fn action(&mut self, view: &ViewData, host: &mut Host, action: Action) -> Result {
        match action {
            Action::Pointer(inside) => {
                self.pointer = inside;
                self.visibility.panel_hover(inside);
                self.activity(view);
            }
            Action::Moved(xy) if self.drag_until.is_some() => {
                self.placement.moved(xy);
                self.drag_until = Some(Instant::now() + FADE_OUT);
            }
            Action::Moved(_) => {}
            Action::Scale => self.placement.dirty = true,
            Action::Close => self.hide(),
            Action::Ui(verb, payload) => {
                self.activity(view);
                match verb.as_str() {
                    "send" if self.dictation.is_none() => self.submit(view, host, payload)?,
                    "voice" => self.voice(view)?,
                    "voice-cancel" => self.cancel_dictation(),
                    "stop" => {
                        self.stop();
                        self.ui
                            .set_answer(view.tr("CompactAIWindow.response_interrupted").into());
                    }
                    "reply" => self.reply(view)?,
                    "drag" => self.drag_until = Some(Instant::now() + Duration::from_millis(450)),
                    "escape" if self.dictation.is_some() => self.cancel_dictation(),
                    "escape" => self.hide(),
                    _ => {}
                }
            }
        }
        Ok(())
    }

    fn command(&mut self, view: &ViewData, host: &mut Host, cmd: &str, data: &Value) -> Result {
        match cmd {
            "open" | "position" => {
                if data["instance"] != self.instance {
                    return Ok(());
                }
                self.placement.update(data);
                if cmd == "open" && flag(data, "visible") {
                    self.reveal(view)?;
                }
            }
            "reset_position" => {
                self.placement.offset = None;
                self.placement.dirty = true;
            }
            "show" => {
                if self.mode != Mode::Manual && flag(&view.cfg, "compact_ai_window_enabled") {
                    self.mode(Mode::Manual);
                    self.speech_until = None;
                }
                self.reveal(view)?;
            }
            "hide" => {
                self.cancel_dictation();
                if self.mode == Mode::Manual {
                    if self.visible()
                        && (self.turn.is_some() || self.draft() || self.screen.is_some())
                    {
                        self.mode(Mode::Reply);
                        self.activity(view);
                    } else {
                        self.hide()
                    }
                }
            }
            "hover" => {
                let inside = flag(data, "inside");
                self.visibility
                    .pet_hover(inside, flag(data, "reveal"), Instant::now());
                if !inside {
                    self.activity(view)
                }
            }
            "event" => self.event(view, data),
            "invalidate" => {
                let request = data["request"].as_u64();
                if request.is_none()
                    || self
                        .screen
                        .as_ref()
                        .is_some_and(|s| Some(s.request) == request)
                {
                    self.invalidate();
                    self.sync_target(view)?;
                }
            }
            "present" => {
                let code = self.present(view, data).unwrap_or("presentation_failed");
                let conv = self
                    .screen
                    .as_ref()
                    .and_then(|s| s.conv.id.parse::<i64>().ok());
                host.compact_reply(
                    &self.character,
                    "receipt",
                    json!({"request":data["request"],"code":code,"conv_id":conv}),
                )?;
            }
            _ => {}
        }
        Ok(())
    }
}

impl Drop for Bubble {
    fn drop(&mut self) {
        self.stop();
        let _ = self.ui.hide();
    }
}

pub struct CompactHost {
    view: ViewData,
    host: Host,
    roles: HashMap<String, Bubble>,
    tx: Sender<Envelope>,
    actions: Receiver<Envelope>,
    generation: u64,
}

impl CompactHost {
    pub fn new(args: Args, cfg: Value, service: ChatService, host: Host) -> Result<Self> {
        chat_ui::chat_backend(|attributes| {
            #[cfg(windows)]
            let attributes = {
                use slint::winit_030::winit::platform::windows::WindowAttributesExtWindows;
                attributes
                    .with_skip_taskbar(true)
                    .with_undecorated_shadow(false)
            };
            attributes.with_active(false).with_resizable(false)
        })
        .select()
        .map_err(|e| e.to_string())?;
        let (tx, actions) = mpsc::channel();
        let mut app = Self {
            view: ViewData::new(args, cfg, service),
            host,
            roles: HashMap::new(),
            tx,
            actions,
            generation: 0,
        };
        if !app.view.args.stdio {
            let key = app.view.args.character.clone();
            if key.is_empty() {
                return Err("--compact requires --stdio or --character".into());
            }
            let mut bubble = Bubble::new(&app.view, key.clone(), "standalone".into(), 0, &app.tx)?;
            bubble.reveal(&app.view)?;
            app.roles.insert(key, bubble);
        }
        Ok(app)
    }

    fn settings(&mut self) -> Result {
        let args = &self.view.args;
        let service = ChatService::open(&args.config, &args.db, &args.base_dir)?;
        self.view.load_settings()?;
        self.view.svc = service;
        for b in self.roles.values_mut() {
            if !flag(&self.view.cfg, "asr_enabled") {
                b.cancel_dictation();
            }
            if !flag(&self.view.cfg, "tts_enabled") && b.dictation.is_none() {
                b.stop_audio();
            }
            if b.target.user != self.view.svc.user_key() {
                b.park();
                b.stop();
                b.invalidate();
                b.ui.set_answer("".into());
            }
            b.sync_target(&self.view)?;
            b.theme(&self.view);
            b.activity(&self.view);
        }
        Ok(())
    }

    fn event(&mut self, event: Event) -> Result {
        match event {
            Event::Settings => self.settings()?,
            Event::PeerPosition(data) => {
                if let Some(b) = self.roles.get_mut(string(&data["character"])) {
                    b.placement.follow(&b.instance, &data);
                }
            }
            Event::History(data) if data["user_key"] == self.view.svc.user_key() => {
                if let Some(b) = self.roles.get_mut(string(&data["character"])) {
                    b.sync_target(&self.view)?;
                }
            }
            Event::Compact {
                character,
                command,
                data,
            } => {
                if command == "close" {
                    self.roles.remove(&character);
                    return Ok(());
                }
                if command == "open" {
                    let instance = string(&data["instance"]);
                    if self
                        .roles
                        .get(&character)
                        .is_none_or(|b| b.instance != instance)
                    {
                        self.generation = self.generation.wrapping_add(1);
                        let bubble = Bubble::new(
                            &self.view,
                            character.clone(),
                            instance.into(),
                            self.generation,
                            &self.tx,
                        )?;
                        self.roles.insert(character.clone(), bubble);
                    }
                }
                if let Some(b) = self.roles.get_mut(&character) {
                    b.command(&self.view, &mut self.host, &command, &data)?;
                } else if command == "present" {
                    self.host.compact_reply(
                        &character,
                        "receipt",
                        json!({"request":data["request"],"code":"changed"}),
                    )?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    pub fn tick(&mut self) {
        let events = self.host.poll();
        if events.contains(&Event::Shutdown) {
            self.roles.clear();
            let _ = slint::quit_event_loop();
            return;
        }
        // If a cancellation has already arrived, never show or persist its
        // corresponding screen message even for a single frame.
        let mut events = events.into_iter();
        while let Some(event) = events.next() {
            if let Event::Compact {
                character,
                command,
                data,
            } = &event
            {
                if command == "present"
                    && events.as_slice().iter().any(|later| {
                        let Event::Compact {
                            character: owner,
                            command: next,
                            data: next_data,
                        } = later
                        else {
                            return false;
                        };
                        owner == character
                            && (matches!(next.as_str(), "open" | "close")
                                || (next == "invalidate"
                                    && (next_data["request"].is_null()
                                        || next_data["request"] == data["request"])))
                    })
                {
                    let receipt = json!({"request":data["request"],"code":"changed"});
                    let _ = self.host.compact_reply(character, "receipt", receipt);
                    continue;
                }
            }
            if let Err(error) = self.event(event) {
                eprintln!("compact chat: {error}");
            }
        }
        for _ in 0..512 {
            let Ok((character, generation, action)) = self.actions.try_recv() else {
                break;
            };
            if let Some(b) = self
                .roles
                .get_mut(&character)
                .filter(|b| b.generation == generation)
            {
                if let Err(error) = b.action(&self.view, &mut self.host, action) {
                    b.ui.set_answer(error.into());
                }
            }
        }
        for b in self.roles.values_mut() {
            b.tick(&self.view, &mut self.host)
        }
        if !self.view.args.stdio && self.roles.values().all(|b| !b.visible()) {
            let _ = slint::quit_event_loop();
        }
    }
}

/// Uses the same winit loop as the desktop smoke test. The two views use
/// different temporary databases so this cannot affect the main-window checks.
#[cfg(all(test, windows))]
pub(crate) fn exercise_compact(parent: &ViewData, host: &mut Host) -> Result {
    let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
    let args = Args {
        data_dir: dir.path().to_owned(),
        base_dir: parent.args.base_dir.clone(),
        db: dir.path().join("data.db"),
        config: dir.path().join("config.json"),
        pet: [480, 360, 140, 210],
        ..Default::default()
    };
    let cfg = json!({"user_name":"first","screen_awareness_enabled":true,"asr_enabled":true});
    std::fs::write(&args.config, cfg.to_string()).map_err(|e| e.to_string())?;
    let svc = ChatService::open(&args.config, &args.db, &args.base_dir)?;
    let mut view = ViewData::new(args, cfg, svc);
    let (tx, rx) = mpsc::channel();
    let mut bubble = Bubble::new(&view, "test".into(), "pet".into(), 1, &tx)?;
    let invoke = |bubble: &mut Bubble, host: &mut Host, view: &ViewData, verb: &str| -> Result {
        bubble.ui.invoke_action(verb.into(), bubble.ui.get_draft());
        for (_, _, action) in rx.try_iter() {
            bubble.action(view, host, action)?;
        }
        Ok(())
    };

    let request = json!({"instance":"pet", "request":1,"user_key":"first",
        "conv_id":null,"text":"隔离测试消息","expires_ms":now_ms()+5000});
    assert_eq!(bubble.present(&view, &request)?, "presented");
    assert!(bubble.visible() && bubble.ui.get_passive() && bubble.ui.get_speech());
    let first = view.svc.latest_private("test")?.unwrap();
    assert_eq!(
        view.svc.history(&first, None, 1)?[0].content,
        "隔离测试消息"
    );
    assert_eq!(bubble.present(&view, &request)?, "changed");
    invoke(&mut bubble, host, &view, "reply")?;
    assert!(!bubble.ui.get_passive() && bubble.ui.get_speech());
    bubble.ui.set_draft("未发送的草稿".into());
    invoke(&mut bubble, host, &view, "escape")?;
    assert!(!bubble.visible() && !bubble.draft() && !bubble.drafts.is_empty());
    let repeat = json!({"instance":"pet", "request":2,"user_key":"first",
        "conv_id":first.id.parse::<i64>().unwrap(),"text":"再次显示","expires_ms":now_ms()+5000});
    assert_eq!(bubble.present(&view, &repeat)?, "presented");
    assert!(!bubble.draft());
    invoke(&mut bubble, host, &view, "reply")?;
    assert_eq!(bubble.ui.get_draft(), "未发送的草稿");
    assert!(bubble.drafts.is_empty());
    let next = view.svc.new_conversation(&["test".into()])?;
    view.svc.save_external_reply(&next, "其他对话")?;
    assert!(bubble.sync_target(&view)?);
    assert!(!bubble.draft() && !bubble.visible());
    view.svc.delete_conversation(&next)?;
    assert!(bubble.sync_target(&view)?);
    assert!(!bubble.draft());
    bubble.reveal(&view)?;
    assert_eq!(bubble.ui.get_draft(), "未发送的草稿");
    // Returning while auto-hide is fading must not start a second entrance
    // or let the previous deadline dismiss the editor under the pointer.
    bubble.ui.set_fade(0.);
    bubble.hide_at = Some(Instant::now() + FADE_OUT);
    bubble.action(&view, host, Action::Pointer(true))?;
    assert!(bubble.hide_at.is_none());
    assert_eq!(bubble.ui.get_fade(), 1.);
    assert!(bubble.visible());
    assert_eq!(bubble.ui.get_draft(), "未发送的草稿");
    bubble.action(&view, host, Action::Pointer(false))?;
    assert!(bubble.ui.get_mic_enabled());
    let (voice_tx, events) = mpsc::channel();
    let (token, _) = view.svc.import_remote_images(vec![]);
    bubble.dictation = Some(Dictation::new(
        &view,
        bubble.ui.get_draft(),
        (token, events),
    ));
    voice_tx
        .send(VoiceEvent::Device("CPU · FP32".into()))
        .unwrap();
    voice_tx.send(VoiceEvent::Recording).unwrap();
    voice_tx.send(VoiceEvent::Partial("临时".into())).unwrap();
    bubble.tick(&view, host);
    assert!(bubble.ui.get_voice().recording);
    assert_eq!(bubble.ui.get_voice().device, "CPU · FP32");
    assert_eq!(bubble.ui.get_draft(), "未发送的草稿");
    invoke(&mut bubble, host, &view, "voice")?;
    assert!(!bubble.ui.get_voice().recording);
    voice_tx
        .send(VoiceEvent::Transcribed("最终".into()))
        .unwrap();
    voice_tx.send(VoiceEvent::Done).unwrap();
    bubble.tick(&view, host);
    assert!(!bubble.ui.get_voice().active);
    assert_eq!(bubble.ui.get_draft(), "未发送的草稿最终");
    bubble.ui.set_draft("@记忆".into());
    invoke(&mut bubble, host, &view, "send")?;
    let deadline = Instant::now() + Duration::from_secs(2);
    while bubble.turn.is_some() && Instant::now() < deadline {
        bubble.tick(&view, host);
        std::thread::sleep(Duration::from_millis(2));
    }
    assert!(!bubble.ui.get_busy());
    assert!(bubble.ui.get_answer().contains("暂无明确记录"));
    assert_eq!(view.svc.history(&first, None, 5)?.len(), 2);
    bubble.ui.set_draft("第一位用户的私有内容".into());
    std::fs::write(&view.args.config, r#"{"user_name":"second"}"#).map_err(|e| e.to_string())?;
    view.svc = ChatService::open(&view.args.config, &view.args.db, &view.args.base_dir)?;
    assert!(bubble.sync_target(&view)?);
    assert!(bubble.ui.get_answer().is_empty() && !bubble.draft());
    assert!(view.svc.history(&first, None, 1).is_err());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn translated_or_disabled_voice_waits_for_full_reply() {
        assert!(!stream_speech(&json!({})));
        assert!(stream_speech(&json!({"tts_enabled":true})));
        assert!(!stream_speech(
            &json!({"tts_enabled":true, "tts_streaming":false})
        ));
        assert!(!stream_speech(
            &json!({"tts_enabled":true, "tts_language":"Japanese"})
        ));
        assert!(stream_speech(
            &json!({"tts_enabled":true, "tts_language":"Japanese",
            "tts_translate_to_selected_language":false})
        ));
    }
    #[test]
    fn receipt_checks_identity_expiration_and_busy() {
        let mut data = json!({"text":"hello","instance":"pet1","user_key":"u","conv_id":null,"expires_ms":now_ms()+10_000});
        assert_eq!(eligible(&data, "pet1", "u", None, false), Ok(()));
        assert_eq!(eligible(&data, "pet2", "u", None, false), Err("changed"));
        assert_eq!(eligible(&data, "pet1", "v", None, false), Err("changed"));
        assert_eq!(eligible(&data, "pet1", "u", None, true), Err("busy"));
        let c = Conversation {
            id: "3".into(),
            ..Default::default()
        };
        assert_eq!(
            eligible(&data, "pet1", "u", Some(&c), false),
            Err("changed")
        );
        data["conv_id"] = json!(3);
        assert_eq!(eligible(&data, "pet1", "u", Some(&c), false), Ok(()));
        data["expires_ms"] = json!(1);
        assert_eq!(
            eligible(&data, "pet1", "u", Some(&c), false),
            Err("timeout")
        );
    }
    #[test]
    fn native_positions_follow_the_open_instance_across_outputs() {
        let mut p = Placement::new([0; 4]);
        p.update(&json!({"screens":[
            {"geometry":[0,0,1920,1080],"bounds":[0,0,1920,1040],"scale":1.},
            {"geometry":[-1920,0,1280,720],"bounds":[-1920,0,1280,680],"scale":1.5}
        ]}));
        let mut frame = json!({"instance":"new","output_origin":[-1920,0],"scale":1.5,
            "x":-1740,"y":48,"w":270,"h":330});
        p.follow("old", &frame);
        assert_eq!(p.pet, [0; 4]);
        p.follow("new", &frame);
        assert_eq!(p.pet, [-1800, 32, 180, 220]);
        assert_eq!(p.bounds, Some([-1920, 0, 1280, 680]));
        assert_eq!(p.physical([-1800, 32]), [-1740, 48]);
        p.dirty = false;
        p.follow("new", &frame);
        assert!(!p.dirty);
        frame["x"] = json!(245);
        frame["wayland_scale"] = json!(2.);
        p.follow("new", &frame);
        assert!(p.dirty);
        assert_eq!(p.pet, [122, 24, 135, 165]);
        assert_eq!(p.bounds, Some([0, 0, 1920, 1040]));
        assert_eq!(p.physical([122, 24]), [122, 24]);
        p.follow("new", &json!({"instance":"new","x":1,"h":2}));
        assert_eq!(p.pet, [122, 24, 135, 165]);
    }

    #[test]
    fn mixed_dpi_roundtrip_on_negative_monitor() {
        let mut p = Placement::new([0; 4]);
        p.update(&json!({"origin":[-1920,0],"scale":1.5,"bounds":[-1920,0,1280,720],"x":-1800,"y":32,"w":180,"h":220}));
        let xy = p.physical([-1700, 40]);
        assert_eq!(xy, [-1590, 60]);
        p.moved(xy);
        assert_eq!(p.offset, Some([100, 8]));
    }
    #[test]
    fn compact_external_events_use_first_header_and_append_unicode() {
        let first = event_text(
            "",
            &json!({"source":"工具","text":"准备","progress":0.25}),
            "stream",
            "工作中",
        );
        assert_eq!(first, "工具: 工作中 25%\n准备");
        assert_eq!(
            event_text(&first, &json!({"text":"中"}), "stream", "工作中"),
            "工具: 工作中 25%\n准备中"
        );
        assert_eq!(
            event_text(
                &first,
                &json!({"mode":"replace_raw","text":"ok"}),
                "done",
                "完成"
            ),
            "ok"
        );
        assert_eq!(event_text(&first, &json!({}), "clear", ""), "");
        assert_eq!(
            event_text("", &json!({"text":"雪".repeat(5000)}), "stream", "流")
                .chars()
                .count(),
            4000
        );
    }
    #[test]
    fn passive_lifetime_is_independent_of_manual_auto_hide() {
        let cfg = json!({"compact_ai_window_enabled":true,"compact_ai_window_auto_hide":true,"compact_ai_window_auto_hide_seconds":3});
        assert_eq!(timeout(&cfg, Mode::Manual), Some(Duration::from_secs(3)));
        assert_eq!(timeout(&cfg, Mode::Passive), None);
        assert_eq!(timeout(&cfg, Mode::Reply), Some(Duration::from_secs(12)));
    }
}
