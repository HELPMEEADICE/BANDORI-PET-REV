use crate::{
    dictation::Dictation,
    flag,
    presentation::{file, initial, item, model, sources, speech_key, ViewData},
    string, Result,
};
use chat_core::{Draft, Drafts, Target, PAGE_SIZE};
use chat_host::{Args, Event, Host};
use chat_services::{CancelToken, ChatService, Conversation, Message, ReplyEvent, VoiceEvent};
use chat_ui::{
    slint::{
        self,
        winit_030::{
            winit::{
                event::{MouseScrollDelta, WindowEvent},
                window::Theme,
            },
            EventResult, WinitWindowAccessor,
        },
        ComponentHandle, Image, LogicalSize, Model, VecModel,
    },
    ChatLine, ChatWindow, ListEntry, Palette,
};
use serde_json::{json, Value};
use std::{
    cell::{Cell, RefCell},
    path::Path,
    rc::Rc,
    sync::mpsc::{self, Receiver},
    time::{Duration, Instant},
};

#[cfg(any(windows, test))]
mod browser_drop;
mod companion;
mod dialogs;
mod imports;
mod plugin_tools;
mod popup;
mod remote;
mod sidebar;
mod stream;
#[cfg(windows)]
mod windows_drop;
#[cfg(all(test, windows))]
mod windows_tests;
use dialogs::Dialog;

type Input = (String, i32, String);
type Job<T> = (CancelToken, Receiver<T>);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Submission {
    Editor,
    Dictation,
    External,
}

struct Speaker {
    character: String,
    message: slint::SharedString,
}

/// Only the latest parent focus request can be satisfied by the next frame.
/// RedrawRequested is observed just before Slint draws. The next timer tick
/// runs after that handler returns, so no focus is acknowledged during show().
#[derive(Default)]
struct FocusAcks {
    requested: Cell<Option<u64>>,
    presented: Cell<Option<u64>>,
    sent: Cell<Option<u64>>,
}

impl FocusAcks {
    fn redraw(&self) {
        if let Some(seq) = self.requested.take() {
            self.presented.set(Some(seq));
        }
    }

    fn notify(&self, send: impl FnOnce(u64) -> Result) {
        if let Some(seq) = self.presented.get() {
            if self.sent.get() != Some(seq) && send(seq).is_ok() {
                self.sent.set(Some(seq));
            }
        }
    }

    fn close(&self) -> Option<u64> {
        self.requested.set(None);
        self.sent.set(None);
        self.presented.take()
    }
}

// Host events are processed before queued Slint actions. Stamp each action
// when it is emitted, so changing the target or reopening the editor cannot
// deliver the previous window's draft or a stale message index.
struct WindowInputs {
    tx: mpsc::Sender<(u64, Input)>,
    generation: Cell<u64>,
    computer: RefCell<Option<CancelToken>>,
    focus: FocusAcks,
}

impl WindowInputs {
    fn channel() -> (Rc<Self>, Receiver<(u64, Input)>) {
        let (tx, rx) = mpsc::channel();
        (
            Rc::new(Self {
                tx,
                generation: Cell::default(),
                computer: RefCell::default(),
                focus: FocusAcks::default(),
            }),
            rx,
        )
    }

    fn send(&self, action: Input) -> std::result::Result<(), mpsc::SendError<(u64, Input)>> {
        // Cancel immediately from either close callback, even if saving
        // geometry or draining the host queue takes a while.
        if action.0 == "close" {
            self.invalidate();
        }
        self.tx.send((self.generation.get(), action))
    }

    fn invalidate(&self) {
        self.generation.set(self.generation.get().wrapping_add(1));
        if let Some(token) = self.computer.borrow().as_ref() {
            token.cancel();
        }
    }

    fn accepts(&self, generation: u64, kind: &str, visible: bool) -> bool {
        matches!(kind, "close" | "focus" | "theme")
            || (visible && self.generation.get() == generation)
    }
}

pub struct Desktop {
    // Revoke the OLE target while the native window is still alive.
    #[cfg(windows)]
    drop_target: Option<Result<windows_drop::Registration>>,
    ui: ChatWindow,
    view: ViewData,
    host: Host,
    exiting: bool,
    inputs: Receiver<(u64, Input)>,
    sender: Rc<WindowInputs>,
    cursor: Rc<std::cell::Cell<(i32, i32)>>,
    popup: Option<chat_ui::PopupSurface>,
    popup_generation: i32,
    active: Conversation,
    sidebar: Vec<Option<Conversation>>,
    messages: Vec<Message>,
    rows: Rc<VecModel<ChatLine>>,
    older: bool,
    anchor: Option<(f32, f32)>,
    dialog: Dialog,
    companion: companion::State,
    plugins: Vec<Value>,
    plugin_tools: Vec<Value>,
    calls: Option<plugin_tools::Requests>,
    drafts: Drafts,
    files: Vec<Value>,
    imports: Option<imports::ImageImports>,
    reply: Option<chat_services::Reply>,
    voice: Option<Job<VoiceEvent>>,
    dictation: Option<Dictation>,
    speech_input: Option<chat_services::SpeechInput>,
    speaker: Option<Speaker>,
    speech_queue: std::collections::VecDeque<(Speaker, String, String)>,
    partial: Option<Message>,
    submitted: Option<Draft>,
    remote: bool,
    focused: bool,
    history_pending: bool,
    avatar_click: Option<Instant>,
    shake: Option<(Instant, slint::PhysicalPosition)>,
    saved_sizes: [LogicalSize; 2],
    visible: bool,
}

fn latest(svc: &ChatService, members: &[String]) -> Result<Conversation> {
    match svc.conversations(members)?.into_iter().next() {
        Some(c) => Ok(c),
        None => svc.new_conversation(members),
    }
}
fn target(c: &Conversation) -> Target {
    Target {
        user: c.user_key.clone(),
        key: c.key(),
        conversation: c.id.clone(),
    }
}

impl Desktop {
    pub fn new(args: Args, cfg: Value, service: ChatService, host: Host) -> Result<Self> {
        let active = latest(
            &service,
            if !args.start_private_chat && args.group_characters.len() > 1 {
                &args.group_characters
            } else {
                std::slice::from_ref(&args.character)
            },
        )?;
        let ui = ChatWindow::new().map_err(|e| e.to_string())?;
        chat_ui::install_chat(&ui);
        // Avoid Windows' modal sizing loop. Keep Slint processing redraws
        // between size requests on the DirectComposition surface.
        #[cfg(windows)]
        {
            // Spare pixels must be transparent during the drag.
            ui.set_manual_resize(
                std::env::var("WGPU_BACKEND")
                    .is_ok_and(|backend| backend.eq_ignore_ascii_case("dx12")),
            );
            let weak = ui.as_weak();
            ui.on_resize_window(move |width, height, finish| {
                if let Some(ui) = weak.upgrade() {
                    let window = ui.window();
                    let scale = window.scale_factor();
                    let size = slint::PhysicalSize::new(
                        (width * scale).round() as u32,
                        (height * scale).round() as u32,
                    );
                    if let Some(actual) = window.with_winit_window(|raw| raw.inner_size()) {
                        let actual = slint::PhysicalSize::new(actual.width, actual.height);
                        // DX12 ResizeBuffers drains the presentation queue. Grow in
                        // chunks during capture, then fit the HWND exactly on release.
                        let target = if finish {
                            size
                        } else {
                            slint::PhysicalSize::new(
                                actual.width.max(size.width.next_multiple_of(384)),
                                actual.height.max(size.height.next_multiple_of(256)),
                            )
                        };
                        if actual != target {
                            window.set_size(target);
                        }
                    }
                }
            });
        }
        let rows = Rc::new(VecModel::default());
        ui.set_messages(rows.clone().into());
        let (tx, inputs) = WindowInputs::channel();
        let weak = ui.as_weak();
        let output = tx.clone();
        ui.on_action(move |kind, i, text| {
            if matches!(kind.as_str(), "drag" | "resize") {
                if let Some(w) = weak.upgrade() {
                    crate::move_window(w.window(), kind == "resize")
                }
            } else {
                let _ = output.send((kind.into(), i, text.into()));
            }
        });
        let output = tx.clone();
        ui.window().on_close_requested(move || {
            let _ = output.send(("close".into(), 0, String::new()));
            slint::CloseRequestResponse::KeepWindowShown
        });
        let weak = ui.as_weak();
        let sender = tx.clone();
        let cursor = Rc::new(std::cell::Cell::new((0, 0)));
        let pointer = cursor.clone();
        ui.window().on_winit_window_event(move |window, ev| {
            let send = |kind: &str, i, text| {
                let _ = tx.send((kind.into(), i, text));
            };
            match ev {
                WindowEvent::RedrawRequested if tx.focus.requested.get().is_some() => {
                    // Wayland does not expose the mapped state. In that case
                    // Slint's visibility and a redraw on the live surface suffice.
                    if window.is_visible()
                        && window.with_winit_window(|w| {
                            w.is_visible() != Some(false) && w.is_minimized() != Some(true)
                        }) == Some(true)
                    {
                        tx.focus.redraw();
                    }
                }
                WindowEvent::CursorMoved { position, .. } => {
                    pointer.set((position.x.round() as i32, position.y.round() as i32))
                }
                WindowEvent::Focused(b) => {
                    if !b {
                        if let Some(ui) = weak.upgrade() {
                            ui.invoke_finish_resize();
                        }
                    }
                    send("focus", *b as i32, String::new());
                }
                WindowEvent::ThemeChanged(_) => send("theme", 0, String::new()),
                WindowEvent::HoveredFile(_) => send("hover", 1, String::new()),
                WindowEvent::HoveredFileCancelled => send("hover", 0, String::new()),
                WindowEvent::DroppedFile(p) => send("drop", 0, p.to_string_lossy().into_owned()),
                WindowEvent::MouseWheel { delta, .. } => {
                    let up = match delta {
                        MouseScrollDelta::LineDelta(_, y) => *y > 0.,
                        MouseScrollDelta::PixelDelta(pos) => pos.y > 0.,
                    };
                    if up {
                        if let Some(w) = weak.upgrade() {
                            w.set_following(false)
                        }
                    }
                }
                _ => {}
            }
            EventResult::Propagate
        });
        let view = ViewData::new(args, cfg, service);
        let mut app = Self {
            #[cfg(windows)]
            drop_target: None,
            ui,
            view,
            host,
            exiting: false,
            inputs,
            sender,
            cursor,
            popup: None,
            popup_generation: 0,
            active,
            sidebar: vec![],
            messages: vec![],
            rows,
            older: false,
            anchor: None,
            dialog: Dialog::None,
            companion: Default::default(),
            plugins: vec![],
            plugin_tools: vec![],
            calls: None,
            drafts: Drafts::default(),
            files: vec![],
            imports: None,
            reply: None,
            voice: None,
            dictation: None,
            speech_input: None,
            speaker: None,
            speech_queue: Default::default(),
            partial: None,
            submitted: None,
            remote: false,
            focused: false,
            history_pending: false,
            avatar_click: None,
            shake: None,
            saved_sizes: [LogicalSize::new(880., 680.), LogicalSize::new(420., 620.)],
            visible: false,
        };
        app.settings();
        app.reload(PAGE_SIZE)?;
        app.sidebar()?;
        if !app.view.args.headless {
            app.show()?
        }
        Ok(app)
    }

    fn settings(&self) {
        let cfg = &self.view.cfg;
        let lang = self.view.lang.clone();
        let revue = flag(cfg, "revue_theme");
        self.ui.on_tr(move |key| {
            lang.get(if revue && key == "input_placeholder" {
                "revue_input_placeholder"
            } else {
                &key
            })
            .into()
        });
        self.ui.set_framed(flag(cfg, "chat_window_normal_window"));
        self.ui
            .set_pinned(self.ui.get_framed() && flag(cfg, "chat_window_always_on_top"));
        self.ui
            .set_collapsed(flag(cfg, "group_chat_sidebar_collapsed"));
        self.ui.set_ratio(
            cfg["group_chat_sidebar_ratio"]
                .as_f64()
                .unwrap_or(0.28)
                .clamp(0.18, 0.46) as f32,
        );
        self.ui.set_mic_enabled(flag(cfg, "asr_enabled"));
        self.ui.set_status(self.view.ready());
        self.theme();
    }
    fn theme(&self) {
        let dark = match &self.view.cfg["dark_theme"] {
            Value::Bool(b) => *b,
            Value::String(s) if s == "on" => true,
            Value::String(s) if s == "off" => false,
            _ => self
                .ui
                .window()
                .with_winit_window(|w| w.theme() == Some(Theme::Dark))
                .unwrap_or_default(),
        };
        self.ui.global::<Palette>().set_dark(dark);
    }
    fn show(&mut self) -> Result {
        if !self.visible {
            let cfg = &self.view.cfg;
            let size = &mut self.saved_sizes[self.ui.get_collapsed() as usize];
            if let (Some(w), Some(h)) = (
                cfg["chat_window_width"].as_f64(),
                cfg["chat_window_height"].as_f64(),
            ) {
                *size =
                    LogicalSize::new((w as f32).clamp(360., 8192.), (h as f32).clamp(520., 8192.));
            }
            self.ui.window().set_size(*size);
            self.ui.show().map_err(|e| e.to_string())?;
            self.sender.invalidate();
            self.visible = true;
            self.theme();
            if let (Some(x), Some(y)) =
                (cfg["chat_window_x"].as_i64(), cfg["chat_window_y"].as_i64())
            {
                let pos = slint::LogicalPosition::new(x as f32, y as f32);
                let scale = self.ui.window().scale_factor();
                let valid = self
                    .ui
                    .window()
                    .with_winit_window(|w| {
                        w.available_monitors().any(|m| {
                            let p = m.position();
                            let s = m.size();
                            let (x, y) = (pos.x * scale, pos.y * scale);
                            x + 100. > p.x as f32
                                && y >= p.y as f32
                                && x + 50. < p.x as f32 + s.width as f32
                                && y + 40. < p.y as f32 + s.height as f32
                        })
                    })
                    .unwrap_or(false);
                if valid {
                    self.ui.window().set_position(pos)
                }
            }
            self.ui.invoke_scroll_bottom();
            #[cfg(windows)]
            self.ensure_drop_target();
        }
        self.ui.window().with_winit_window(|w| {
            w.set_minimized(false);
            w.focus_window();
        });
        self.ui.invoke_focus_editor();
        Ok(())
    }
    #[cfg(windows)]
    fn ensure_drop_target(&mut self) {
        // show() may run before winit creates the HWND. Defer until the first
        // active event-loop tick in that case. Try only once per visible window.
        if self.drop_target.is_none() && self.ui.window().has_winit_window() {
            let target = windows_drop::install(&self.ui, self.sender.clone());
            if let Err(e) = &target {
                eprintln!("Chat drag and drop: {e}");
            }
            self.drop_target = Some(target);
        }
    }
    fn close(&mut self, force: bool) -> Result {
        if self.exiting {
            return Ok(());
        }
        let exiting = force || !flag(&self.view.cfg, "companion_enabled");
        if self.visible || exiting {
            // A parent may receive another hotkey as soon as hide() returns.
            // Publish our last completed presentation before releasing the HWND.
            if let Err(error) = self.host.closing(exiting, self.sender.focus.close()) {
                eprintln!("chat closing notification: {error}");
            }
        }
        self.exiting = exiting;
        self.invalidate_editor();
        #[cfg(windows)]
        self.drop_target.take();
        if self.sender.computer.borrow().is_some() {
            self.stop_audio();
        }
        self.avatar_click = None;
        if let Some((_, origin)) = self.shake.take() {
            self.ui.window().set_position(origin)
        }
        self.dismiss();
        if self.visible {
            let win = self.ui.window();
            let k = win.scale_factor();
            let p = win.position().to_logical(k);
            // A host close can arrive during mouse capture.
            let s = LogicalSize::new(self.ui.get_chat_width(), self.ui.get_chat_height());
            self.ui.invoke_finish_resize();
            if s.width > 0. && s.height > 0. {
                let preferences = json!({
                    "chat_window_x":p.x.round() as i32,"chat_window_y":p.y.round() as i32,
                    "chat_window_width":s.width.round() as i32,"chat_window_height":s.height.round() as i32,
                    "group_chat_sidebar_ratio":self.ui.get_ratio(),"group_chat_sidebar_collapsed":self.ui.get_collapsed()
                });
                let saved = if exiting {
                    self.view.svc.update_exit_preferences(&preferences)
                } else {
                    self.view.svc.update_preferences(&preferences)
                };
                if let Err(e) = saved {
                    eprintln!("Chat preferences: {e}");
                }
            }
            if let Err(error) = self.ui.hide() {
                if !exiting {
                    return Err(error.to_string());
                }
                eprintln!("chat hide: {error}");
            }
            self.visible = false;
        }
        if exiting {
            self.stop();
            self.stop_audio();
            slint::quit_event_loop().map_err(|e| e.to_string())?;
        }
        Ok(())
    }
    fn sidebar(&mut self) -> Result {
        let v = &self.view;
        let mut title = v.title(&self.active);
        if self.active.is_group() {
            title = v.tr("group_chat_named").replace("{members}", &title);
        }
        self.ui.set_initial(initial(&title));
        self.ui.set_name(title.into());
        self.ui.set_portrait(v.portrait(&self.active));
        // Switching an existing row leaves the model, scroll offset and all
        // row positions intact. Rebuild on new history, edits or settings.
        if sidebar::select(&self.sidebar, &self.ui.get_sidebar_items(), &self.active) {
            return Ok(());
        }
        let mut current = self.active.clone();
        if let Some(m) = self.messages.last() {
            current.title = m
                .content
                .lines()
                .next()
                .unwrap_or("")
                .chars()
                .take(96)
                .collect();
            current.updated_at = m.created_at.clone();
        }
        let pinned = |c: &Conversation| {
            v.cfg["pinned_chat_keys"]
                .as_array()
                .is_some_and(|p| p.contains(&json!(c.key())))
        };
        let chats = sidebar::ordered(
            v.svc.private_conversations()?,
            v.svc.group_chats()?,
            current,
            pinned,
        );
        let mut entries = vec![];
        self.sidebar.clear();
        for group in [false, true] {
            entries.push(ListEntry {
                heading: true,
                ..item(v.tr(if group {
                    "group_chats"
                } else {
                    "private_chats"
                }))
            });
            self.sidebar.push(None);
            for c in chats.iter().filter(|c| c.is_group() == group) {
                let name = v.title(c);
                let row = ListEntry {
                    selected: c.key() == self.active.key(),
                    pinned: pinned(c),
                    initials: initial(&name),
                    detail: if c.title.is_empty() {
                        v.tr("private_empty_preview").into()
                    } else {
                        let stamp = c.updated_at.get(5..16).unwrap_or("");
                        format!("{}  {}", stamp, c.title.replace(['\r', '\n'], " "))
                            .trim()
                            .into()
                    },
                    avatar: v.portrait(c),
                    badge: v
                        .tr(if group {
                            "group_chat_short"
                        } else {
                            "private_chat_short"
                        })
                        .into(),
                    ..item(name)
                };
                entries.push(row);
                self.sidebar.push(Some(c.clone()));
            }
        }
        self.ui.set_sidebar_items(model(entries));
        Ok(())
    }
    fn draft(&self) -> Draft {
        Draft {
            body: self.ui.get_draft().into(),
            attachments: self.files.clone(),
        }
    }
    fn update_files(&self) {
        self.show_files(self.files.len());
    }
    // A draft restore or removal also replaces the model. Only animate
    // items appended by a real import, never its previously visible siblings.
    fn show_files(&self, first_new: usize) {
        self.ui.set_first_new_file(first_new as i32);
        self.ui
            .set_files(model(self.files.iter().map(file).collect()))
    }
    fn switch(&mut self, c: Conversation) -> Result {
        self.idle()?;
        let messages = self.view.svc.history(&c, None, PAGE_SIZE)?;
        self.invalidate_editor();
        self.avatar_click = None;
        self.dismiss();
        self.stop_audio();
        self.drafts.save(target(&self.active), self.draft());
        self.active = c;
        let draft = self.drafts.take(&target(&self.active));
        self.ui.set_draft(draft.body.into());
        self.files = draft.attachments;
        self.update_files();
        self.ui.set_status(self.view.ready());
        self.load(messages, PAGE_SIZE);
        self.sidebar()
    }
    fn load(&mut self, messages: Vec<Message>, limit: usize) {
        self.anchor = None;
        self.older = messages.len() >= limit;
        self.messages = messages;
        self.rows.set_vec(
            self.messages
                .iter()
                .map(|m| self.view.line(m, false))
                .collect::<Vec<_>>(),
        );
        self.ui.invoke_scroll_bottom();
    }
    fn reload(&mut self, limit: usize) -> Result {
        let messages = self.view.svc.history(&self.active, None, limit)?;
        self.load(messages, limit);
        Ok(())
    }
    fn scroll(&mut self) -> Result {
        if let Some((y, h)) = self.anchor.take() {
            self.ui
                .set_scroll_position(y + h - self.ui.get_scroll_height());
        } else if self.older
            && matches!(self.dialog, Dialog::None)
            && !self.ui.get_following()
            && self.ui.get_scroll_position() > -24.
            && self.reply.is_none()
        {
            let mut older = self.view.svc.history(
                &self.active,
                self.messages.first().map(|m| m.id),
                PAGE_SIZE,
            )?;
            self.older = older.len() >= PAGE_SIZE;
            if !older.is_empty() {
                self.anchor = Some((self.ui.get_scroll_position(), self.ui.get_scroll_height()));
                older.append(&mut self.messages);
                self.messages = older;
                self.rows.set_vec(
                    self.messages
                        .iter()
                        .map(|m| self.view.line(m, false))
                        .collect::<Vec<_>>(),
                );
            }
        }
        Ok(())
    }
    fn poke_effect(&mut self) {
        let w = self.ui.window();
        if !self.visible
            || w.with_winit_window(|raw| raw.is_minimized() == Some(true))
                .unwrap_or(false)
        {
            return;
        }
        let original = self
            .shake
            .take()
            .map(|(_, pos)| pos)
            .unwrap_or_else(|| w.position());
        self.shake = Some((Instant::now(), original));
    }
    fn update_position(&mut self) {
        let Some((started, mut pos)) = self.shake else {
            return;
        };
        let t = (started.elapsed().as_secs_f32() / 0.36).min(1.);
        let phase = 1. - (1. - t).powi(3);
        let keys = [
            (0., 0.),
            (0.18, -8.),
            (0.36, 8.),
            (0.55, -4.),
            (0.74, 4.),
            (1., 0.),
        ];
        if let Some(segment) = keys.windows(2).find(|k| phase <= k[1].0) {
            let [(a, x), (b, y)] = [segment[0], segment[1]];
            let offset = x + (y - x) * (phase - a) / (b - a);
            pos.x += (offset * self.ui.window().scale_factor()).round() as i32;
        }
        self.ui.window().set_position(pos);
        if t >= 1. {
            self.shake = None;
        }
    }
    pub fn tick(&mut self) {
        if let Err(e) = self.poll() {
            self.ui.set_status(e.into())
        }
    }
    fn poll(&mut self) -> Result {
        if self.exiting {
            return Ok(());
        }
        self.sender.focus.notify(|seq| self.host.focused(seq));
        for event in self.host.poll() {
            if let Err(e) = self.event(event) {
                self.ui.set_status(e.into());
            }
            if self.exiting {
                return Ok(());
            }
        }
        while let Ok((generation, (kind, i, text))) = self.inputs.try_recv() {
            if !self.sender.accepts(generation, &kind, self.visible) {
                continue;
            }
            if let Err(e) = self.action(&kind, i, &text) {
                self.ui.set_status(e.into())
            }
            if self.exiting {
                return Ok(());
            }
        }
        if self.avatar_click.is_some_and(|t| t <= Instant::now()) {
            self.avatar_click = None;
            self.history()?;
        }
        self.poll_imports();
        self.dispatch_tools();
        self.collect()?;
        self.poll_companion();
        self.update_position();
        if self.reply.is_none() && self.history_pending && matches!(self.dialog, Dialog::None) {
            self.history_pending = false;
            self.reload(PAGE_SIZE.max(self.messages.len()))?;
            self.sidebar()?;
        }
        if self.visible {
            #[cfg(windows)]
            self.ensure_drop_target();
            self.scroll()?;
        }
        let interacting = self.reply.is_some()
            || self.dictation.is_some()
            || (self.visible
                && (self.focused
                    || !self.ui.get_draft().is_empty()
                    || !self.files.is_empty()
                    || self.imports.is_some()));
        let id = if self.active.is_group() {
            None
        } else {
            self.active.id.parse::<i64>().ok()
        };
        self.host.send(&format!(
            "CHAT_INTERACTION\t{}",
            json!([
                interacting,
                self.active.user_key,
                self.active.members[0],
                id
            ])
        ))?;
        Ok(())
    }
}

#[cfg(test)]
mod input_tests {
    use super::*;

    #[test]
    fn close_never_acknowledges_a_request_without_a_completed_redraw() {
        let focus = FocusAcks::default();
        focus.requested.set(Some(7));
        assert_eq!(focus.close(), None);
        focus.redraw();
        focus.notify(|_| panic!("closed presentation"));
        focus.requested.set(Some(8));
        focus.requested.set(Some(9));
        focus.redraw();
        focus.notify(|seq| {
            assert_eq!(seq, 9);
            Err("bounded writer busy".into())
        });
        assert_eq!(focus.sent.get(), None);
        focus.notify(|seq| {
            assert_eq!(seq, 9);
            Ok(())
        });
        assert_eq!(focus.sent.get(), Some(9));
        focus.notify(|_| panic!("duplicate confirmation"));
        focus.requested.set(Some(10));
        assert_eq!(focus.close(), Some(9));
        assert_eq!(focus.close(), None);
    }

    #[test]
    fn queued_actions_do_not_cross_conversations_or_profiles() {
        let (editor, queue) = WindowInputs::channel();
        for kind in ["send", "drop", "drop-images", "edit-commit", "stop"] {
            editor.send((kind.into(), 0, "old".into())).unwrap();
        }
        editor.invalidate();
        for (generation, (kind, _, _)) in queue.try_iter() {
            assert!(!editor.accepts(generation, &kind, true));
        }
        editor.send(("send".into(), 0, "current".into())).unwrap();
        let (generation, (kind, _, _)) = queue.try_recv().unwrap();
        assert!(editor.accepts(generation, &kind, true));
        assert!(!editor.accepts(generation, &kind, false));
    }

    #[test]
    fn close_invalidates_an_earlier_submit_before_the_next_poll() {
        let (editor, queue) = WindowInputs::channel();
        editor.send(("send".into(), 0, "old".into())).unwrap();
        editor.send(("close".into(), 0, String::new())).unwrap();
        let (old, (kind, _, _)) = queue.try_recv().unwrap();
        assert!(!editor.accepts(old, &kind, true));
        let (current, (kind, _, _)) = queue.try_recv().unwrap();
        assert!(editor.accepts(current, &kind, false));
        editor.send(("send".into(), 0, "hidden".into())).unwrap();
        editor.invalidate();
        let (hidden, (kind, _, _)) = queue.try_recv().unwrap();
        assert!(!editor.accepts(hidden, &kind, true));
    }
}
