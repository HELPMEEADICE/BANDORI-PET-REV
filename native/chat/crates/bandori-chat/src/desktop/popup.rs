use super::*;
use chat_ui::PopupSurface;

/// Popup positions are physical onscreen coordinates, including negative monitor origins.
fn fit(point: (i32, i32), size: (i32, i32), bounds: [i32; 4]) -> slint::PhysicalPosition {
    let [x, y, w, h] = bounds;
    slint::PhysicalPosition::new(
        point.0.clamp(x, x + (w - size.0).max(0)),
        point.1.clamp(y, y + (h - size.1).max(0)),
    )
}

/// Keep the pointer at a corner of the flyout. Merely clamping the top-left
/// corner can put a destructive command directly under the opening click.
fn context_position(
    point: (i32, i32),
    size: (i32, i32),
    bounds: [i32; 4],
) -> slint::PhysicalPosition {
    let [x, y, width, height] = bounds;
    let axis = |anchor: i32, extent: i32, start: i32, span: i32| {
        let remaining = start + span - anchor;
        if remaining < extent && anchor - start > remaining {
            anchor - extent
        } else {
            anchor
        }
    };
    fit(
        (
            axis(point.0, size.0, x, width),
            axis(point.1, size.1, y, height),
        ),
        size,
        bounds,
    )
}

#[cfg(windows)]
fn work_area((x, y): (i32, i32)) -> Option<[i32; 4]> {
    use windows::Win32::{
        Foundation::POINT,
        Graphics::Gdi::{GetMonitorInfoW, MonitorFromPoint, MONITORINFO, MONITOR_DEFAULTTONEAREST},
    };
    let mut info = MONITORINFO {
        cbSize: std::mem::size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: The monitor is a borrowed system handle. The initialized
    // MONITORINFO outlives the synchronous call and has the requested size.
    unsafe {
        let monitor = MonitorFromPoint(POINT { x, y }, MONITOR_DEFAULTTONEAREST);
        if monitor.is_invalid() || !GetMonitorInfoW(monitor, &mut info).as_bool() {
            return None;
        }
    }
    let r = info.rcWork;
    (r.right > r.left && r.bottom > r.top).then_some([
        r.left,
        r.top,
        r.right - r.left,
        r.bottom - r.top,
    ])
}

impl Desktop {
    pub(super) fn show_popup(&mut self, kind: &str, heading: &str, preview: Image) -> Result {
        if !self.visible {
            return Err("No parent window".into());
        }
        let surface = PopupSurface::new().map_err(|e| e.to_string())?;
        chat_ui::install_popup(&surface);
        let parent = self.ui.window();
        let monitor = parent
            .with_winit_window(|w| w.current_monitor())
            .flatten()
            .ok_or("No monitor")?;
        let size = parent.size();
        let origin = parent
            .with_winit_window(|w| w.inner_position().ok())
            .flatten()
            .map(|pos| (pos.x, pos.y))
            .unwrap_or((parent.position().x, parent.position().y));
        let pos = self.cursor.get();
        let context = matches!(kind, "message-menu" | "sidebar-menu" | "source");
        let anchor = (origin.0 + pos.0, origin.1 + pos.1);
        let parent_dpi = monitor.scale_factor();
        // A window can span monitors. Select the display at the click, even
        // when most of the parent belongs to a different scale or work area.
        let monitor = if context {
            parent
                .with_winit_window(|window| {
                    window.available_monitors().find(|display| {
                        let p = display.position();
                        let s = display.size();
                        (p.x..p.x + s.width as i32).contains(&anchor.0)
                            && (p.y..p.y + s.height as i32).contains(&anchor.1)
                    })
                })
                .flatten()
                .unwrap_or(monitor)
        } else {
            monitor
        };
        let scale = parent.scale_factor() * (monitor.scale_factor() / parent_dpi) as f32;
        let p = monitor.position();
        let s = monitor.size();
        let area = [p.x, p.y, s.width as i32, s.height as i32];
        #[cfg(windows)]
        let area = if context {
            work_area(anchor).unwrap_or(area)
        } else {
            area
        };
        let serial = self.popup_generation;
        let labels = self.view.lang.clone();
        surface.on_tr(move |key| labels.get(&key).into());
        surface
            .global::<Palette>()
            .set_dark(self.ui.global::<Palette>().get_dark());
        surface.set_work_width(area[2] as f32 / scale);
        surface.set_work_height(area[3] as f32 / scale);
        surface.set_kind(kind.into());
        surface.set_heading(heading.into());
        surface.set_rows(self.ui.get_choices());
        surface.set_confirm(self.ui.get_confirm());
        surface.set_preview(preview);
        let output = self.sender.clone();
        surface.on_action(move |action, i, text| {
            let _ = output.send((action.into(), i, text.into()));
        });
        let output = self.sender.clone();
        surface.window().on_close_requested(move || {
            let _ = output.send(("popup-close".into(), serial, String::new()));
            slint::CloseRequestResponse::HideWindow
        });
        let modal = kind != "preview";
        let output = self.sender.clone();
        surface.window().on_winit_window_event(move |_, e| {
            if modal && matches!(e, WindowEvent::Focused(false)) {
                let _ = output.send(("popup-close".into(), serial, String::new()));
            }
            EventResult::Propagate
        });
        let kind = kind.to_string();
        let pinned = self.ui.get_pinned();
        let adjust = move |popup: &PopupSurface| {
            let px = |x: f32| (x * scale).round() as i32;
            let (w, h) = (
                px(popup.get_target_width()).clamp(1, area[2]),
                px(popup.get_target_height()).clamp(1, area[3]),
            );
            let local = match kind.as_str() {
                "preview" => ((size.width as i32 - w) / 2, (size.height as i32 - h) / 2),
                "picker" => (px(12.), size.height as i32 - px(12.) - h),
                "history" => (pos.0 - px(16.), px(46.)),
                _ => pos,
            };
            let point = if context {
                context_position(anchor, (w, h), area)
            } else {
                fit((origin.0 + local.0, origin.1 + local.1), (w, h), area)
            };
            popup
                .window()
                .set_size(slint::PhysicalSize::new(w as u32, h as u32));
            popup.window().set_position(point);
        };
        adjust(&surface);
        surface.show().map_err(|e| e.to_string())?;
        surface.window().with_winit_window(|w| {
            #[cfg(windows)]
            if context {
                use slint::winit_030::winit::platform::windows::{
                    CornerPreference, WindowExtWindows,
                };
                w.set_skip_taskbar(true);
                w.set_corner_preference(CornerPreference::Round);
                w.set_undecorated_shadow(true);
            }
            if pinned {
                w.set_window_level(slint::winit_030::winit::window::WindowLevel::AlwaysOnTop)
            }
            w.focus_window();
        });
        let weak = surface.as_weak();
        slint::Timer::single_shot(Duration::from_millis(50), move || {
            if let Some(surface) = weak.upgrade() {
                adjust(&surface)
            }
        });
        self.popup = Some(surface);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn context_actions_flip_around_the_cursor_and_avoid_the_taskbar() {
        let area = [-1920, 20, 1920, 1040];
        let menu = (220, 211);
        for (pointer, expected) in [
            ((-1800, 50), (-1800, 50)),
            ((-20, 60), (-240, 60)),
            ((-1710, 1000), (-1710, 789)),
            ((-75, 900), (-295, 689)),
            ((-220, 849), (-220, 849)),
        ] {
            assert_eq!(
                context_position(pointer, menu, area),
                slint::PhysicalPosition::new(expected.0, expected.1)
            );
        }
        assert_eq!(
            context_position((4, 2), menu, [0, 0, 120, 150]),
            slint::PhysicalPosition::new(0, 0)
        );
    }
    #[test]
    fn menus_stay_inside_the_monitor_including_the_left_screen() {
        assert_eq!(
            fit((-34, 1170), (410, 200), [-1920, 0, 1920, 1200]),
            slint::PhysicalPosition::new(-410, 1000)
        );
        assert_eq!(
            fit((80, 34), (300, 600), [0, 20, 160, 400]),
            slint::PhysicalPosition::new(0, 20)
        );
    }
}
