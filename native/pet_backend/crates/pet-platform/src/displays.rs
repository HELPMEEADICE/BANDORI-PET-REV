use pet_window::MonitorInfo;
use serde_json::{json, Value};

#[cfg(target_os = "linux")]
mod wayland;

#[cfg(any(target_os = "linux", test))]
fn output_size(
    mode: Option<[i32; 2]>,
    logical: Option<[i32; 2]>,
    rotated: bool,
    scale: i32,
) -> Option<([i32; 2], f64)> {
    let mode = mode
        .filter(|[w, h]| *w > 0 && *h > 0)
        .map(|[w, h]| if rotated { [h, w] } else { [w, h] });
    let scale = f64::from(scale.max(1));
    if let Some([w, h]) = logical.filter(|[w, h]| *w > 0 && *h > 0) {
        let effective = mode
            .map(|[width, _]| f64::from(width) / f64::from(w))
            .filter(|ratio| (0.5..=8.).contains(ratio))
            .unwrap_or(scale);
        return Some(([w, h], effective));
    }
    Some((
        mode?.map(|n| (f64::from(n) / scale).round().max(1.) as i32),
        scale,
    ))
}

#[cfg(windows)]
fn scale(rect: [i32; 4]) -> f64 {
    use windows_sys::Win32::{
        Foundation::POINT,
        Graphics::Gdi::{MonitorFromPoint, MONITOR_DEFAULTTONEAREST},
        UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI},
    };
    let (mut x, mut y) = (96, 96);
    // SAFETY: MonitorFromPoint returns a borrowed handle, and the two
    // output pointers remain valid for the duration of the DPI query.
    unsafe {
        let monitor = MonitorFromPoint(
            POINT {
                x: rect[0],
                y: rect[1],
            },
            MONITOR_DEFAULTTONEAREST,
        );
        if GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &mut x, &mut y) == 0 && x > 0 {
            return x as f64 / 96.0;
        }
    }
    1.0
}

/// Windows and X11 supply physical desktops with unscaled output origins.
/// macOS and native Wayland already report logical desktop coordinates.
fn snapshot(
    mut monitors: Vec<(MonitorInfo, f64)>,
    cursor: Option<(f32, f32)>,
    physical: bool,
) -> Value {
    monitors.sort_by_key(|(m, _)| !m.is_primary);
    let original = cursor
        .filter(|(x, y)| x.is_finite() && y.is_finite())
        .map(|(x, y)| [x.round_ties_even() as i32, y.round_ties_even() as i32]);
    let mut point = original;
    let mut screens = Vec::with_capacity(monitors.len());
    for (m, scale) in monitors {
        let [left, top, width, height] = m.geometry;
        if width <= 0 || height <= 0 || !scale.is_finite() || scale <= 0. {
            continue;
        }
        let axis = |value: i32, origin: i32| {
            if !physical {
                return value;
            }
            let delta = (f64::from(value) - f64::from(origin)) / scale;
            (f64::from(origin) + delta.round_ties_even()) as i32
        };
        let rect = |[x, y, w, h]: [i32; 4]| [axis(x, left), axis(y, top), axis(w, 0), axis(h, 0)];
        if let Some([x, y]) = original {
            if x >= left
                && y >= top
                && x < left.saturating_add(width)
                && y < top.saturating_add(height)
            {
                point = Some([axis(x, left), axis(y, top)]);
            }
        }
        let work = rect(m.work);
        screens.push(json!({
            "name": m.name, "geometry": rect(m.geometry), "available": work, "bounds": work, "scale": scale,
        }));
    }
    let mut result = json!({"screens": screens});
    if let Some(p) = point {
        result["cursor"] = json!(p);
    }
    result
}

#[cfg(windows)]
pub fn desktop() -> Value {
    let screens = pet_window::placement::monitors()
        .into_iter()
        .map(|m| {
            let scale = scale(m.geometry);
            (m, scale)
        })
        .collect();
    snapshot(screens, pet_window::cursor_position(), true)
}

#[cfg(target_os = "macos")]
pub fn desktop() -> Value {
    match crate::tray::Tray::desktop() {
        Some(data) => snapshot(data.screens, data.cursor, false),
        None => json!({"screens":[]}),
    }
}

#[cfg(target_os = "linux")]
pub fn desktop() -> Value {
    if pet_window::is_wayland_session() {
        if let Some(monitors) = wayland::monitors().filter(|m| !m.is_empty()) {
            let mut result = snapshot(monitors, None, false);
            result["work_area_known"] = Value::Bool(false);
            return result;
        }
    }
    let screens = pet_window::x11::scaled_monitors();
    snapshot(screens, pet_window::x11::cursor_position(), true)
}

#[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
pub fn desktop() -> Value {
    snapshot(Vec::new(), None, false)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn display(name: &str, primary: bool, geometry: [i32; 4], work: [i32; 4]) -> MonitorInfo {
        MonitorInfo {
            name: name.into(),
            is_primary: primary,
            geometry,
            work,
            manufacturer: String::new(),
            model: String::new(),
            serial: String::new(),
        }
    }

    #[test]
    fn windows_physical_to_logical_keeps_the_output_origin() {
        let secondary = display(
            "secondary",
            false,
            [-1920, -150, 1920, 1080],
            [-1920, -120, 1920, 1050],
        );
        let primary = display("primary", true, [0, 0, 2560, 1440], [0, 0, 2560, 1360]);
        let result = snapshot(
            vec![(secondary, 1.5), (primary, 2.)],
            Some((-1800., -60.)),
            true,
        );
        assert_eq!(result["screens"][0]["name"], "primary");
        assert_eq!(result["screens"][0]["geometry"], json!([0, 0, 1280, 720]));
        assert_eq!(
            result["screens"][1]["geometry"],
            json!([-1920, -150, 1280, 720])
        );
        assert_eq!(
            result["screens"][1]["bounds"],
            json!([-1920, -130, 1280, 700])
        );
        assert_eq!(result["cursor"], json!([-1840, -90]));
    }

    #[test]
    fn appkit_and_wayland_points_are_not_scaled_twice() {
        let screen = display(
            "screen",
            true,
            [-1280, 0, 1280, 720],
            [-1280, 25, 1280, 695],
        );
        let value = snapshot(vec![(screen.clone(), 2.)], Some((-400., 300.)), false);
        assert_eq!(
            value["screens"][0]["available"],
            json!([-1280, 25, 1280, 695])
        );
        assert_eq!(value["cursor"], json!([-400, 300]));
        let wayland = snapshot(vec![(screen, 1.25)], None, false);
        assert_eq!(wayland["screens"][0]["scale"], 1.25);
        assert!(wayland.get("cursor").is_none());
    }
}
#[test]
fn fractional_and_rotated_wayland_outputs_use_the_logical_dimensions() {
    assert_eq!(
        output_size(Some([2560, 1440]), Some([2048, 1152]), false, 2),
        Some(([2048, 1152], 1.25))
    );
    assert_eq!(
        output_size(Some([2560, 1440]), None, true, 2),
        Some(([720, 1280], 2.))
    );
    assert_eq!(
        output_size(None, Some([810, 1440]), true, 1),
        Some(([810, 1440], 1.))
    );
    assert_eq!(output_size(Some([0, 0]), None, true, 0), None);
}
