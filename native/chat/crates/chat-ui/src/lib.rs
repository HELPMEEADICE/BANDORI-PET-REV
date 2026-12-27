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

use slint::{winit_030::winit::window::WindowAttributes, ComponentHandle};

/// Call at process startup, before spawning any worker threads.
pub fn configure_wgpu() {
    // Permit Vulkan llvmpipe and DX12 WARP on machines without a hardware
    // adapter. This skips Slint's GPU-only probe, not wgpu's adapter selection.
    std::env::set_var("SLINT_WGPU_CPU", "1");
    // Most Windows Vulkan surfaces cannot composite transparent chat windows.
    #[cfg(windows)]
    {
        if std::env::var_os("WGPU_BACKEND").is_none() {
            std::env::set_var("WGPU_BACKEND", "dx12");
        }
        // The default DX12 HWND swap chain discards the scene's alpha.
        std::env::set_var("WGPU_DX12_PRESENTATION_SYSTEM", "DxgiFromVisual");
    }
}

pub fn chat_backend(
    customize: impl Fn(WindowAttributes) -> WindowAttributes + 'static,
) -> slint::BackendSelector {
    slint::BackendSelector::new()
        .backend_name("winit".into())
        .renderer_name("femtovg-wgpu".into())
        .with_winit_window_attributes_hook(move |attrs| {
            #[cfg(windows)]
            let attrs = {
                use slint::winit_030::winit::platform::windows::WindowAttributesExtWindows;
                // Let DirectComposition supply the window contents from creation.
                let dx12 = std::env::var("WGPU_BACKEND")
                    .is_ok_and(|backend| backend.eq_ignore_ascii_case("dx12"));
                attrs
                    .with_no_redirection_bitmap(dx12)
                    .with_transparent(true)
            };
            customize(attrs)
        })
}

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
    window.on_selected_text(|body, anchor, cursor| {
        let range = anchor.min(cursor) as usize..anchor.max(cursor) as usize;
        body.as_str().get(range).unwrap_or_default().into()
    });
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
