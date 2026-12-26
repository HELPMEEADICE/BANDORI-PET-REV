//! Initialization-cost probe for a transparent 380 x 380 Slint window.
//! Run as a temporary chat-ui example. This does not render the radial artwork.
use chat_ui::slint::{self, ComponentHandle, Timer};
use std::time::{Duration, Instant};

slint::slint! {
    export component Probe inherits Window {
        width: 380px;
        height: 380px;
        no-frame: true;
        background: transparent;
        Rectangle { width: 60px; height: 60px; border-radius: 30px; background: #2a2a2a; }
    }
}
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let t = Instant::now();
    chat_ui::configure_wgpu();
    chat_ui::chat_backend(|attrs| attrs.with_active(false)).select()?;
    let window = Probe::new()?;
    let done = std::cell::Cell::new(false);
    window.window().set_rendering_notifier(move |state, _| {
        if matches!(state, slint::RenderingState::AfterRendering) && !done.replace(true) {
            println!("First AfterRendering: {:?}", t.elapsed());
            Timer::single_shot(Duration::from_millis(800), || {
                let _ = slint::quit_event_loop();
            });
        }
    })?;
    window.run()?;
    Ok(())
}
