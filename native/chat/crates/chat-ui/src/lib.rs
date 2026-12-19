//! The chat processes share Slint definitions but own their state independently.
pub use slint;
slint::include_modules!();

pub mod avatars;
mod compact_paint;
mod control_paint;
mod dialog_paint;
mod drop_paint;
mod icon_paint;
mod panel_paint;
#[cfg(windows)]
mod text;

use slint::ComponentHandle;

fn install_text(paint: TextPaint<'_>) {
    #[cfg(windows)]
    text::install(paint);
    #[cfg(not(windows))]
    {
        paint.on_raster(|_| slint::Image::default());
        paint.on_selection(|_, _| slint::Image::default());
    }
}

pub fn install_chat(window: &ChatWindow) {
    install_text(window.global::<TextPaint>());
    control_paint::install(window.global::<ControlPaint>());
    icon_paint::install(window.global::<ControlPaint>());
    dialog_paint::install(window.global::<DialogPaint>());
    drop_paint::install(window);
    panel_paint::install(window.global::<PanelPaint>());
}

pub fn install_popup(window: &PopupSurface) {
    install_text(window.global::<TextPaint>());
    control_paint::install(window.global::<ControlPaint>());
    icon_paint::install(window.global::<ControlPaint>());
    dialog_paint::install(window.global::<DialogPaint>());
}

pub fn install_compact(window: &CompactWindow) {
    install_text(window.global::<TextPaint>());
    control_paint::install(window.global::<ControlPaint>());
    icon_paint::install(window.global::<ControlPaint>());
    compact_paint::install(window);
}
