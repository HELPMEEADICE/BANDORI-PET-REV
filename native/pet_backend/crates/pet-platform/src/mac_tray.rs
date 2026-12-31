//! AppKit objects stay on the process main thread. The runtime owns a proxy
//! and receives menu/hotkey actions via its usual bounded event channel.
use super::{Action, Spec};
use crate::shortcuts::{Dispatch, Shortcuts};
use std::{
    collections::HashMap,
    io,
    sync::{mpsc, Arc, OnceLock},
    time::Duration,
};
use tokio::sync::oneshot;
use tray_icon::{
    menu::{Menu, MenuEvent, MenuId, MenuItem},
    Icon, TrayIcon, TrayIconBuilder,
};
use winit::{
    application::ApplicationHandler,
    event::WindowEvent,
    event_loop::{ActiveEventLoop, EventLoop, EventLoopProxy},
    platform::macos::{ActivationPolicy, EventLoopBuilderExtMacOS},
    window::WindowId,
};

enum Command {
    Desktop(mpsc::SyncSender<pet_window::macos::Desktop>),
    Create(Spec, Dispatch, mpsc::SyncSender<io::Result<()>>),
    Notify(String, String, oneshot::Sender<bool>),
    Update(Spec),
    Click(MenuId),
    Remove,
    Exit,
}
static PROXY: OnceLock<EventLoopProxy<Command>> = OnceLock::new();

pub fn on_main_thread<T: Send + 'static>(
    run: impl FnOnce() -> T + Send + 'static,
) -> io::Result<T> {
    let events = EventLoop::<Command>::with_user_event()
        .with_activation_policy(ActivationPolicy::Accessory)
        .with_default_menu(false)
        .build()
        .map_err(io::Error::other)?;
    PROXY
        .set(events.create_proxy())
        .map_err(|_| io::Error::other("AppKit already running"))?;
    let proxy = events.create_proxy();
    MenuEvent::set_event_handler(Some(move |event: MenuEvent| {
        let _ = proxy.send_event(Command::Click(event.id));
    }));
    struct Stop(EventLoopProxy<Command>);
    impl Drop for Stop {
        fn drop(&mut self) {
            let _ = self.0.send_event(Command::Exit);
        }
    }
    let stop = Stop(events.create_proxy());
    let owner = std::thread::Builder::new()
        .name("BandoriPet runtime".into())
        .spawn(move || {
            let _guard = stop;
            run()
        })?;
    let mut app = App(None);
    let result = events.run_app(&mut app);
    if let Some(state) = app.0.take() {
        (state.dispatch)(Action::Exit)
    }
    result.map_err(io::Error::other)?;
    owner
        .join()
        .map_err(|_| io::Error::other("runtime thread failed"))
}

struct State {
    icon: TrayIcon,
    dispatch: Dispatch,
    keys: Shortcuts,
    actions: HashMap<MenuId, Action>,
}
fn icon(spec: &Spec) -> io::Result<Icon> {
    let img = image::open(&spec.icon)
        .map_err(io::Error::other)?
        .thumbnail(36, 36)
        .into_rgba8();
    let (w, h) = img.dimensions();
    Icon::from_rgba(img.into_raw(), w, h).map_err(io::Error::other)
}
fn menu(spec: &Spec) -> io::Result<(Menu, HashMap<MenuId, Action>)> {
    let menu = Menu::new();
    let mut actions = HashMap::new();
    for (label, action, enabled) in &spec.items {
        let item = MenuItem::new(label, *enabled, None);
        if *enabled {
            actions.insert(item.id().clone(), action.clone());
        }
        menu.append(&item).map_err(io::Error::other)?;
    }
    Ok((menu, actions))
}
impl State {
    fn start(spec: Spec, dispatch: Dispatch) -> io::Result<Self> {
        let (menu, actions) = menu(&spec)?;
        let icon = TrayIconBuilder::new()
            .with_tooltip(&spec.tooltip)
            .with_icon(icon(&spec)?)
            .with_menu(Box::new(menu))
            .build()
            .map_err(io::Error::other)?;
        let mut keys = Shortcuts::new(dispatch.clone());
        keys.configure(&spec.hotkeys);
        Ok(Self {
            icon,
            dispatch,
            keys,
            actions,
        })
    }
    fn update(&mut self, spec: Spec) -> io::Result<()> {
        let (menu, actions) = menu(&spec)?;
        self.icon
            .set_icon(Some(icon(&spec)?))
            .map_err(io::Error::other)?;
        self.icon
            .set_tooltip(Some(&spec.tooltip))
            .map_err(io::Error::other)?;
        self.icon.set_menu(Some(Box::new(menu)));
        self.actions = actions;
        self.keys.configure(&spec.hotkeys);
        Ok(())
    }
}

// Keep the existing non-bundled development executable supported. The
// legacy Foundation API can post from it without an application delegate.
#[allow(deprecated)]
fn notify(title: &str, body: &str) -> bool {
    use objc2_foundation::{NSString, NSUserNotification, NSUserNotificationCenter};
    let message = NSUserNotification::new();
    message.setTitle(Some(&NSString::from_str(title)));
    message.setInformativeText(Some(&NSString::from_str(body)));
    let center = NSUserNotificationCenter::defaultUserNotificationCenter();
    center.deliverNotification(&message);
    center.deliveredNotifications().containsObject(&message)
}
struct App(Option<State>);
impl ApplicationHandler<Command> for App {
    fn resumed(&mut self, _: &ActiveEventLoop) {
        if let Some(state) = &self.0 {
            (state.dispatch)(Action::Resume)
        }
    }
    fn window_event(&mut self, _: &ActiveEventLoop, _: WindowId, _: WindowEvent) {}
    fn user_event(&mut self, event_loop: &ActiveEventLoop, event: Command) {
        match event {
            Command::Desktop(reply) => {
                if let Some(desktop) = pet_window::macos::desktop() {
                    let _ = reply.try_send(desktop);
                }
            }
            Command::Exit => event_loop.exit(),
            Command::Create(spec, dispatch, ready) => {
                let result = State::start(spec, dispatch).map(|state| self.0 = Some(state));
                if ready.send(result).is_err() {
                    self.0 = None
                }
            }
            Command::Update(spec) => {
                if let Some(state) = &mut self.0 {
                    if let Err(e) = state.update(spec) {
                        tracing::warn!(%e,"tray update failed")
                    }
                }
            }
            Command::Click(id) => {
                if let Some(state) = &self.0 {
                    if let Some(action) = state.actions.get(&id) {
                        (state.dispatch)(action.clone());
                    }
                }
            }
            Command::Notify(title, text, reply) => {
                let _ = reply.send(notify(&title, &text));
            }
            Command::Remove => self.0 = None,
        }
    }
}
pub struct Tray(EventLoopProxy<Command>);
impl Tray {
    pub(crate) fn desktop() -> Option<pet_window::macos::Desktop> {
        // Never block AppKit waiting for a message addressed to this thread.
        if let Some(snapshot) = pet_window::macos::desktop() {
            return Some(snapshot);
        }
        let (reply, result) = mpsc::sync_channel(1);
        PROXY.get()?.send_event(Command::Desktop(reply)).ok()?;
        result.recv_timeout(Duration::from_millis(80)).ok()
    }

    pub fn start(spec: Spec, send: impl Fn(Action) + Send + Sync + 'static) -> io::Result<Self> {
        let proxy = PROXY
            .get()
            .ok_or_else(|| io::Error::other("AppKit unavailable"))?
            .clone();
        let (tx, rx) = mpsc::sync_channel(1);
        proxy
            .send_event(Command::Create(spec, Arc::new(send), tx))
            .map_err(|_| io::Error::other("AppKit stopped"))?;
        rx.recv_timeout(Duration::from_secs(3))
            .map_err(io::Error::other)??;
        Ok(Self(proxy))
    }
    pub fn update(&self, spec: Spec) -> bool {
        self.0.send_event(Command::Update(spec)).is_ok()
    }
    pub fn notify(&self, title: String, text: String, reply: oneshot::Sender<bool>) {
        if self
            .0
            .send_event(Command::Notify(title, text, reply))
            .is_err()
        {
            tracing::warn!("notification unavailable")
        }
    }
}
impl Drop for Tray {
    fn drop(&mut self) {
        let _ = self.0.send_event(Command::Remove);
    }
}
