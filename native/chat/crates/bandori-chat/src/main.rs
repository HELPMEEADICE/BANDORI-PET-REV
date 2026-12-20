#![cfg_attr(windows, windows_subsystem = "windows")]
mod compact;
mod desktop;
mod presentation;
use chat_host::{Args, Host};
use chat_services::ChatService;
use chat_ui::slint::{self, winit_030::WinitWindowAccessor, Timer, TimerMode};
use serde_json::Value;
use std::{path::Path, time::Duration};

type Result<T = ()> = std::result::Result<T, String>;

fn read_config(path: &Path) -> Result<Value> {
    let bytes = match std::fs::read(path) {
        Ok(v) => v,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(serde_json::json!({})),
        Err(e) => return Err(e.to_string()),
    };
    serde_json::from_slice(bytes.strip_prefix(&[239, 187, 191]).unwrap_or(&bytes))
        .map_err(|e| format!("Invalid chat settings at {}:{}", e.line(), e.column()))
}
fn flag(v: &Value, key: &str) -> bool {
    v[key].as_bool().unwrap_or_default()
}
fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn move_window(w: &slint::Window, resize: bool) {
    w.with_winit_window(|raw| {
        let _ = if resize {
            raw.drag_resize_window(slint::winit_030::winit::window::ResizeDirection::SouthEast)
        } else {
            raw.drag_window()
        };
    });
}
fn uses_wayland() -> bool {
    cfg!(target_os = "linux")
        && ["WAYLAND_DISPLAY", "WAYLAND_SOCKET"]
            .iter()
            .any(|key| std::env::var_os(key).is_some_and(|value| !value.is_empty()))
}

fn chat_renderer() -> &'static str {
    // Softbuffer's Wayland XRGB surfaces discard the alpha of rounded corners.
    if uses_wayland() {
        "femtovg"
    } else {
        "software"
    }
}

fn run() -> Result {
    let mut args = Args::parse(std::env::args().skip(1))?;
    if !args.extra.is_empty() {
        return Err(format!("Unsupported argument: {}", args.extra[0]));
    }
    let cfg = read_config(&args.config)?;
    if !args.compact && args.character.is_empty() {
        args.character = string(&cfg["character"]).to_owned();
    }
    if !args.compact && args.character.is_empty() {
        return Err("No character selected. Supply --character.".into());
    }
    let Some(host) = Host::open(&args)? else {
        return Ok(());
    };
    let service = ChatService::open(&args.config, &args.db, &args.base_dir)?;
    // Keep the event loop alive when the companion is headless or no pet is hovered.
    let timer = Timer::default();
    let result = if args.compact {
        let mut app = compact::CompactHost::new(args, cfg, service, host)?;
        timer.start(TimerMode::Repeated, Duration::from_millis(28), move || {
            app.tick()
        });
        slint::run_event_loop_until_quit()
    } else {
        let icon = image::load_from_memory_with_format(
            include_bytes!("../../../../../chat.ico"),
            image::ImageFormat::Ico,
        )
        .ok()
        .and_then(|img| {
            slint::winit_030::winit::window::Icon::from_rgba(
                img.to_rgba8().into_raw(),
                img.width(),
                img.height(),
            )
            .ok()
        });
        slint::BackendSelector::new()
            .backend_name("winit".into())
            .renderer_name(chat_renderer().into())
            .with_winit_window_attributes_hook(move |attributes| {
                #[cfg(windows)]
                let attributes = {
                    use slint::winit_030::winit::platform::windows::WindowAttributesExtWindows;
                    // The chat window registers one OLE target for files and web images.
                    attributes
                        .with_undecorated_shadow(false)
                        .with_drag_and_drop(false)
                };
                attributes.with_window_icon(icon.clone())
            })
            .select()
            .map_err(|e| e.to_string())?;
        let mut app = desktop::Desktop::new(args, cfg, service, host)?;
        timer.start(TimerMode::Repeated, Duration::from_millis(28), move || {
            app.tick()
        });
        slint::run_event_loop_until_quit()
    };
    timer.stop();
    result.map_err(|e| e.to_string())
}
fn main() {
    if let Err(e) = run() {
        eprintln!("bandori-chat: {e}");
        std::process::exit(1);
    }
}
