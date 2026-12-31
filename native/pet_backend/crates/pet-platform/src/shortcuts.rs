//! Desktop shortcut bindings never capture unmodified typing.
use super::tray::Action;
use global_hotkey::{hotkey::HotKey, GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};
use serde_json::Value;
use std::{
    collections::HashMap,
    sync::{Arc, RwLock},
};

pub(crate) type Dispatch = Arc<dyn Fn(Action) + Send + Sync>;
pub(crate) const NAMES: [(&str, Action); 3] = [
    ("chat", Action::Chat),
    ("settings", Action::Settings),
    ("toggle", Action::Toggle),
];

pub(crate) struct Shortcuts {
    manager: Option<GlobalHotKeyManager>,
    events: Arc<RwLock<HashMap<u32, Action>>>,
    bound: Vec<HotKey>,
    current: Value,
    #[cfg(target_os = "linux")]
    portal: Option<tokio::sync::oneshot::Sender<()>>,
    #[cfg(target_os = "linux")]
    send: Dispatch,
}

impl Shortcuts {
    pub(crate) fn new(send: Dispatch) -> Self {
        let events = Arc::new(RwLock::new(HashMap::<u32, Action>::new()));
        let registry = events.clone();
        let dispatch = send.clone();
        GlobalHotKeyEvent::set_event_handler(Some(move |event: GlobalHotKeyEvent| {
            if event.state() == HotKeyState::Pressed {
                let action = registry
                    .read()
                    .ok()
                    .and_then(|map| map.get(&event.id()).cloned());
                if let Some(action) = action {
                    dispatch(action);
                }
            }
        }));
        Self {
            events,
            manager: None,
            bound: Vec::new(),
            current: Value::Null,
            #[cfg(target_os = "linux")]
            portal: None,
            #[cfg(target_os = "linux")]
            send,
        }
    }
    pub(crate) fn configure(&mut self, spec: &Value) {
        if self.current == *spec {
            return;
        }
        self.clear();
        self.current = spec.clone();
        let bindings: Vec<_> = NAMES
            .into_iter()
            .filter_map(|(key, action)| {
                let text = spec[key].as_str()?.trim();
                if text.is_empty() {
                    return None;
                }
                let binding = match text.parse::<HotKey>() {
                    Ok(value) if !value.mods.is_empty() => value,
                    _ => {
                        tracing::warn!(key, "invalid shortcut");
                        return None;
                    }
                };
                Some((key, action, binding, text.to_owned()))
            })
            .collect();
        if bindings.is_empty() {
            return;
        }
        #[cfg(target_os = "linux")]
        if std::env::var_os("WAYLAND_DISPLAY").is_some() {
            let (tx, rx) = tokio::sync::oneshot::channel();
            self.portal = Some(tx);
            let dispatch = self.send.clone();
            let keys = bindings
                .into_iter()
                .map(|(key, _, _, text)| (key, text))
                .collect();
            tokio::spawn(async move {
                if let Err(e) = portal_shortcuts(keys, dispatch, rx).await {
                    tracing::warn!(%e,"Wayland shortcut portal unavailable");
                }
            });
            return;
        }
        let manager = match GlobalHotKeyManager::new() {
            Ok(m) => m,
            Err(e) => {
                tracing::warn!(%e,"hotkey manager unavailable");
                return;
            }
        };
        for (key, action, binding, _) in bindings {
            match manager.register(binding) {
                Ok(()) => {
                    if let Ok(mut events) = self.events.write() {
                        events.insert(binding.id(), action);
                    }
                    self.bound.push(binding);
                }
                Err(e) => tracing::warn!(%e,key,"shortcut unavailable"),
            }
        }
        self.manager = Some(manager);
    }
    fn clear(&mut self) {
        #[cfg(target_os = "linux")]
        self.portal.take();
        if let Ok(mut map) = self.events.write() {
            map.clear()
        }
        if let Some(manager) = self.manager.take() {
            if let Err(e) = manager.unregister_all(&self.bound) {
                tracing::warn!(%e,"unregister shortcuts failed")
            }
        }
        self.bound.clear();
    }
}
impl Drop for Shortcuts {
    fn drop(&mut self) {
        self.clear()
    }
}

#[cfg(target_os = "linux")]
async fn portal_shortcuts(
    keys: Vec<(&'static str, String)>,
    send: Dispatch,
    mut stop: tokio::sync::oneshot::Receiver<()>,
) -> Result<(), ashpd::Error> {
    use ashpd::desktop::global_shortcuts::{GlobalShortcuts, NewShortcut};
    use futures_util::StreamExt;
    let portal = GlobalShortcuts::new().await?;
    let session = portal.create_session().await?;
    let run = async {
        let shortcuts: Vec<_> = keys
            .iter()
            .map(|(key, text)| {
                let preferred = text
                    .to_ascii_uppercase()
                    .replace("CONTROL+", "CTRL+")
                    .replace("WIN+", "LOGO+");
                NewShortcut::new(*key, format!("BandoriPet {key}"))
                    .preferred_trigger(preferred.as_str())
            })
            .collect();
        let mut events = portal.receive_activated().await?;
        portal
            .bind_shortcuts(&session, &shortcuts, None)
            .await?
            .response()?;
        let id = serde_json::to_value(&session).unwrap_or_default();
        while let Some(event) = events.next().await {
            if id != event.session_handle().as_str() {
                continue;
            }
            if let Some((_, action)) = NAMES
                .into_iter()
                .find(|(key, _)| *key == event.shortcut_id())
            {
                send(action);
            }
        }
        Ok(())
    };
    let result = tokio::select! {_=&mut stop=>Ok(()),result=run=>result};
    session.close().await?;
    result
}
