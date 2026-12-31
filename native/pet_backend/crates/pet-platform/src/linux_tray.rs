//! StatusNotifierItem works on X11 and Wayland without loading Gtk or Qt.
use super::{Action, Spec};
use crate::shortcuts::{Dispatch, Shortcuts};
use ksni::TrayMethods;
use std::{io, sync::Arc, time::Duration};
use tokio::sync::{mpsc, oneshot};

struct Item {
    spec: Spec,
    icon: Vec<ksni::Icon>,
    dispatch: Dispatch,
}
impl Item {
    fn new(spec: Spec, dispatch: Dispatch) -> Self {
        let icon = match image::open(&spec.icon) {
            Ok(image) => {
                let mut data = image.thumbnail(48, 48).into_rgba8();
                for pixel in data.pixels_mut() {
                    pixel.0.rotate_right(1);
                }
                vec![ksni::Icon {
                    width: data.width() as i32,
                    height: data.height() as i32,
                    data: data.into_raw(),
                }]
            }
            Err(e) => {
                tracing::warn!(%e,"tray icon unavailable");
                Vec::new()
            }
        };
        Self {
            spec,
            icon,
            dispatch,
        }
    }
}
impl ksni::Tray for Item {
    fn id(&self) -> String {
        "io.github.bandoripet.BandoriPet".into()
    }
    fn title(&self) -> String {
        self.spec.tooltip.clone()
    }
    fn icon_pixmap(&self) -> Vec<ksni::Icon> {
        self.icon.clone()
    }
    fn activate(&mut self, _x: i32, _y: i32) {
        (self.dispatch)(Action::Settings)
    }
    fn menu(&self) -> Vec<ksni::MenuItem<Self>> {
        self.spec
            .items
            .iter()
            .map(|(label, action, enabled)| {
                let action = action.clone();
                let enabled = *enabled;
                ksni::menu::StandardItem {
                    label: label.replace('_', "__"),
                    enabled,
                    activate: Box::new(move |this: &mut Self| {
                        if enabled {
                            (this.dispatch)(action.clone())
                        }
                    }),
                    ..Default::default()
                }
                .into()
            })
            .collect()
    }
}

enum Command {
    Update(Spec),
    Notify(String, String, oneshot::Sender<bool>),
}
pub struct Tray {
    commands: mpsc::Sender<Command>,
    shortcuts: std::cell::RefCell<Shortcuts>,
    task: tokio::task::JoinHandle<()>,
}
impl Tray {
    pub fn start(spec: Spec, send: impl Fn(Action) + Send + Sync + 'static) -> io::Result<Self> {
        let dispatch: Dispatch = Arc::new(send);
        let mut keys = Shortcuts::new(dispatch.clone());
        keys.configure(&spec.hotkeys);
        let (tx, mut rx) = mpsc::channel(16);
        let (ready, started) = std::sync::mpsc::sync_channel(1);
        let task = tokio::spawn(async move {
            let connection = match zbus::Connection::session().await {
                Ok(conn) => conn,
                Err(e) => {
                    let _ = ready.send(Err(io::Error::other(e)));
                    return;
                }
            };
            let handle = match Item::new(spec, dispatch.clone()).spawn().await {
                Ok(handle) => Some(handle),
                Err(e) => {
                    tracing::warn!(%e,"no StatusNotifier host, notifications remain available");
                    None
                }
            };
            if ready.send(Ok(())).is_err() {
                return;
            }
            while let Some(cmd) = rx.recv().await {
                match cmd {
                    Command::Update(spec) => {
                        if let Some(handle) = &handle {
                            let item = Item::new(spec, dispatch.clone());
                            if handle.update(|state| *state = item).await.is_none() {
                                tracing::warn!("tray disconnected");
                            }
                        }
                    }
                    Command::Notify(title, text, reply) => {
                        if reply.is_closed() {
                            continue;
                        }
                        let result = tokio::time::timeout(
                            Duration::from_secs(2),
                            notify(&connection, &title, &text),
                        )
                        .await;
                        let _ = reply.send(matches!(result, Ok(Ok(_))));
                    }
                }
            }
            if let Some(handle) = handle {
                handle.shutdown().await;
            }
        });
        match started.recv_timeout(Duration::from_secs(2)) {
            Ok(Ok(())) => Ok(Self {
                commands: tx,
                shortcuts: std::cell::RefCell::new(keys),
                task,
            }),
            Ok(Err(e)) => {
                task.abort();
                Err(e)
            }
            Err(e) => {
                task.abort();
                Err(io::Error::other(e))
            }
        }
    }
    pub fn update(&self, spec: Spec) -> bool {
        self.shortcuts.borrow_mut().configure(&spec.hotkeys);
        !self.task.is_finished() && self.commands.try_send(Command::Update(spec)).is_ok()
    }
    pub fn notify(&self, title: String, text: String, reply: oneshot::Sender<bool>) {
        if self
            .commands
            .try_send(Command::Notify(title, text, reply))
            .is_err()
        {
            tracing::warn!("notification queue unavailable")
        }
    }
}

async fn notify(conn: &zbus::Connection, title: &str, text: &str) -> zbus::Result<u32> {
    let service = "org.freedesktop.Notifications";
    let proxy = zbus::Proxy::new(conn, service, "/org/freedesktop/Notifications", service).await?;
    let hints = std::collections::HashMap::<&str, zbus::zvariant::Value>::new();
    let body = text
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;");
    proxy
        .call(
            "Notify",
            &(
                "BandoriPet",
                0u32,
                "",
                title,
                body,
                Vec::<&str>::new(),
                hints,
                -1i32,
            ),
        )
        .await
}
