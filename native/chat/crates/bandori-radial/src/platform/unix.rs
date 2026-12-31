//! One winit loop for every character. Wake it for IPC, platform events and
//! actual animation deadlines. Only visible X11/AppKit menus sample global
//! buttons, at the same rate as the previous non-grabbing popup.
#[path = "outside.rs"]
mod outside;

use outside::OutsideGate;
use std::collections::HashMap;
use std::sync::mpsc::Receiver;
use std::time::{Duration, Instant};

use winit::application::ApplicationHandler;
use winit::dpi::PhysicalPosition;
use winit::event::{ElementState, MouseButton, WindowEvent};
use winit::event_loop::{ActiveEventLoop, ControlFlow, EventLoop};
use winit::keyboard::{Key, NamedKey};
use winit::window::{CursorIcon, Window, WindowId, WindowLevel};

use super::{Desktop, Surface};
use crate::host::{Host, Input};

pub(super) type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const BUTTON_INTERVAL: Duration = Duration::from_millis(25);

pub fn run() -> Result<()> {
    let mut builder = EventLoop::builder();
    super::configure(&mut builder);
    let event_loop = builder.build()?;
    let proxy = event_loop.create_proxy();
    let commands = crate::ipc::start(move || {
        let _ = proxy.send_event(());
    })?;
    let mut app = Application {
        commands,
        host: Host::default(),
        windows: HashMap::new(),
        desktop: None,
        next_check: Instant::now(),
        error: None,
    };
    event_loop.run_app(&mut app)?;
    app.error.map_or(Ok(()), Err)
}

struct Popup {
    // Drop the native backing resources before winit destroys the window.
    surface: Surface,
    window: Window,
    revision: Option<u64>,
    gate: OutsideGate,
    visible: bool,
    pointer: Option<PhysicalPosition<f64>>,
    icon: CursorIcon,
}

struct Application {
    commands: Receiver<String>,
    host: Host,
    windows: HashMap<String, Popup>,
    desktop: Option<Desktop>,
    next_check: Instant,
    error: Option<Box<dyn std::error::Error>>,
}

impl ApplicationHandler for Application {
    fn resumed(&mut self, event_loop: &ActiveEventLoop) {
        if self.desktop.is_none() {
            match Desktop::new(event_loop) {
                Ok(desktop) => self.desktop = Some(desktop),
                Err(err) => {
                    self.error = Some(err);
                    event_loop.exit();
                }
            }
        }
    }

    fn window_event(&mut self, _: &ActiveEventLoop, window_id: WindowId, event: WindowEvent) {
        let Some((id, popup)) = self
            .windows
            .iter_mut()
            .find(|(_, p)| p.visible && p.window.id() == window_id)
        else {
            return;
        };
        // A new SHOW can be pending while both Wayland buffers are busy.
        // Never deliver an event from the old frame to the replacement.
        let Some(view) = self
            .host
            .views
            .get(id)
            .filter(|v| popup.gate.current(v.request_id))
        else {
            return;
        };
        let input = match event {
            WindowEvent::CursorMoved { position, .. } => {
                popup.pointer = Some(position);
                let [x, y] = popup.surface.local(&popup.window, view, position);
                Input::Move(x, y)
            }
            WindowEvent::CursorLeft { .. } => {
                popup.pointer = None;
                Input::Leave
            }
            WindowEvent::MouseInput { button, state, .. } => {
                let point = popup
                    .pointer
                    .map(|p| popup.surface.local(&popup.window, view, p))
                    .or_else(|| {
                        self.desktop
                            .as_ref()?
                            .pointer()
                            .map(|(_, p)| popup.surface.global_to_local(view, p))
                    });
                match (state, button, point) {
                    (ElementState::Released, MouseButton::Left, _) => Input::Up,
                    (ElementState::Pressed, _, Some([x, y])) if !view.interactive(x, y) => {
                        Input::Outside
                    }
                    (ElementState::Pressed, MouseButton::Left, Some([x, y])) => {
                        // A stationary pointer can outlive the previous SHOW.
                        self.host.input(id, Input::Move(x, y));
                        Input::Down
                    }
                    _ => return,
                }
            }
            WindowEvent::KeyboardInput { event, .. }
                if event.state.is_pressed()
                    && event.logical_key == Key::Named(NamedKey::Escape) =>
            {
                Input::Escape
            }
            WindowEvent::CloseRequested => Input::Escape,
            WindowEvent::Resized(_) | WindowEvent::ScaleFactorChanged { .. } => {
                popup.revision = None;
                return;
            }
            WindowEvent::RedrawRequested => {
                popup.surface.expose();
                return;
            }
            _ => return,
        };
        self.host.input(id, input);
    }

    fn about_to_wait(&mut self, event_loop: &ActiveEventLoop) {
        if let Err(err) = self.update(event_loop) {
            self.error = Some(err);
            event_loop.exit();
        }
    }
}

impl Application {
    fn update(&mut self, event_loop: &ActiveEventLoop) -> Result<()> {
        let Some(desktop) = self.desktop.as_mut() else {
            return Ok(());
        };
        crate::ipc::check()?;
        for command in self.commands.try_iter().take(crate::ipc::COMMANDS) {
            if !self.host.command(&command) {
                event_loop.exit();
                return Ok(());
            }
        }
        let now = Instant::now();
        if now >= self.next_check && desktop.sample_buttons() && !self.host.views.is_empty() {
            self.next_check = now + BUTTON_INTERVAL;
            if let Some((down, position)) = desktop.pointer() {
                for (id, popup) in &mut self.windows {
                    if !popup.visible {
                        continue;
                    }
                    let Some(view) = self.host.views.get(id) else {
                        continue;
                    };
                    if !popup.gate.sample(view.request_id, down) {
                        continue;
                    }
                    let [x, y] = popup.surface.global_to_local(view, position);
                    if !view.interactive(x, y) {
                        self.host.input(id, Input::Outside);
                    }
                }
            }
        }

        let mut wake = self.host.tick().map(|delay| now + delay);
        self.windows.retain(|id, popup| {
            if let Some(view) = self.host.views.get(id) {
                if popup.surface.recreate(view) {
                    return false;
                }
            } else {
                if popup.visible {
                    popup.surface.hide(&popup.window);
                    popup.visible = false;
                    popup.pointer = None;
                    popup.revision = None;
                }
                return self.host.retained(id) && popup.surface.reusable();
            }
            true
        });

        for (id, view) in &self.host.views {
            let popup = match self.windows.get_mut(id) {
                Some(popup) => popup,
                None => {
                    let attrs = Window::default_attributes()
                        .with_title("BandoriPet")
                        .with_visible(false)
                        .with_active(false)
                        .with_decorations(false)
                        .with_transparent(true)
                        .with_resizable(false)
                        .with_window_level(WindowLevel::AlwaysOnTop);
                    let (window, surface) = desktop.create(event_loop, attrs, view)?;
                    self.windows.entry(id.clone()).or_insert(Popup {
                        window,
                        surface,
                        revision: None,
                        gate: OutsideGate::default(),
                        visible: false,
                        pointer: None,
                        icon: CursorIcon::Default,
                    })
                }
            };
            if popup.revision != Some(view.revision) {
                if popup.surface.present(&popup.window, view)? {
                    popup.revision = Some(view.revision);
                } else {
                    // All Wayland buffers are still with the compositor. Never
                    // block waiting for release or overwrite a displayed frame.
                    let retry = now + Duration::from_millis(16);
                    wake = Some(wake.map_or(retry, |deadline| deadline.min(retry)));
                    continue;
                }
            }
            if !popup.visible || !popup.gate.current(view.request_id) {
                popup.gate.show(
                    view.request_id,
                    desktop.pointer().is_some_and(|(down, _)| down),
                );
                if desktop.sample_buttons() {
                    // Coordinates from the old window origin are no longer valid.
                    popup.pointer = None;
                }
                popup.surface.show(&popup.window);
                popup.visible = true;
            }
            let icon = match view.cursor() {
                "pointer" => CursorIcon::Pointer,
                "forbidden" => CursorIcon::NotAllowed,
                _ => CursorIcon::Default,
            };
            if icon != popup.icon {
                popup.window.set_cursor(icon);
                popup.icon = icon;
            }
        }

        if !self.host.views.is_empty() && desktop.sample_buttons() {
            wake = Some(wake.map_or(self.next_check, |deadline| deadline.min(self.next_check)));
        }
        event_loop.set_control_flow(wake.map_or(ControlFlow::Wait, ControlFlow::WaitUntil));
        Ok(())
    }
}
