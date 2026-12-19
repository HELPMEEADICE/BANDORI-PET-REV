//! Local X11 only. Do not treat XWayland's partial desktop as full-screen
//! access or bypass Wayland's capture and input permissions.
use super::*;
use x11rb::{
    connection::Connection,
    protocol::{xproto::*, xtest::ConnectionExt as _},
    rust_connection::RustConnection,
};

fn connect() -> Result<(RustConnection, usize)> {
    if std::env::var_os("WAYLAND_DISPLAY").is_some()
        || std::env::var("XDG_SESSION_TYPE").is_ok_and(|s| s == "wayland")
    {
        return Err("当前 Wayland 会话不支持直接桌面操作".into());
    }
    let display = std::env::var("DISPLAY").map_err(|_| "未找到 X11 显示服务")?;
    if !display.starts_with(':') && !display.starts_with("unix:") {
        return Err("仅支持本地 X11 显示服务".into());
    }
    x11rb::connect(Some(&display)).map_err(|_| "无法连接 X11 显示服务".into())
}
pub(super) fn bounds() -> Result<Bounds> {
    let (c, i) = connect()?;
    let screen = &c.setup().roots[i];
    Bounds {
        left: 0,
        top: 0,
        width: screen.width_in_pixels.into(),
        height: screen.height_in_pixels.into(),
    }
    .checked()
}
pub(super) fn capture(b: Bounds) -> Result<RgbImage> {
    let (c, i) = connect()?;
    let setup = c.setup();
    let screen = &setup.roots[i];
    let format = setup
        .pixmap_formats
        .iter()
        .find(|f| f.depth == screen.root_depth)
        .ok_or("无法读取 X11 图像格式")?;
    if format.bits_per_pixel != 32 || setup.image_byte_order != ImageOrder::LSB_FIRST {
        return Err("当前 X11 像素格式不支持截图".into());
    }
    let img = c
        .get_image(
            ImageFormat::Z_PIXMAP,
            screen.root,
            0,
            0,
            b.width as u16,
            b.height as u16,
            u32::MAX,
        )
        .map_err(|_| "无法请求 X11 截图")?
        .reply()
        .map_err(|_| "X11 拒绝读取桌面图像")?;
    if img.data.len() != 4 * (b.width * b.height) as usize {
        return Err("X11 截图数据不完整".into());
    }
    Ok(RgbImage::from_fn(b.width, b.height, |x, y| {
        let offset = (b.width * y + x) as usize * 4;
        image::Rgb([img.data[offset + 2], img.data[offset + 1], img.data[offset]])
    }))
}
fn symbol(name: &str) -> Result<u32> {
    Ok(match name {
        "ctrl" | "control" => 0xffe3,
        "alt" | "option" => 0xffe9,
        "shift" => 0xffe1,
        "enter" | "return" => 0xff0d,
        "tab" => 0xff09,
        "escape" | "esc" => 0xff1b,
        "space" => 0x20,
        "backspace" => 0xff08,
        "delete" | "del" => 0xffff,
        "left" => 0xff51,
        "right" => 0xff53,
        "up" => 0xff52,
        "down" => 0xff54,
        "home" => 0xff50,
        "end" => 0xff57,
        "insert" => 0xff63,
        "pageup" | "pgup" => 0xff55,
        "pagedown" | "pgdn" => 0xff56,
        _ if name.len() == 1 && name.is_ascii() => name.as_bytes()[0].into(),
        _ => {
            0xffbd
                + name
                    .strip_prefix('f')
                    .and_then(|n| n.parse::<u32>().ok())
                    .filter(|n| (1..=12).contains(n))
                    .ok_or("不支持的快捷键")?
        }
    })
}
pub(super) fn apply(action: Action<'_>) -> Result<()> {
    let (c, i) = connect()?;
    let setup = c.setup();
    let root = setup.roots[i].root;
    let pos = c
        .query_pointer(root)
        .map_err(|_| "无法查询 X11 光标")?
        .reply()
        .map_err(|_| "无法查询 X11 光标")?;
    if bounds()?.corner(pos.root_x.into(), pos.root_y.into()) {
        return Err("已触发桌面操作紧急停止".into());
    }
    let input = |kind, detail, x, y| -> Result<()> {
        c.xtest_fake_input(kind, detail, 0, root, x, y, 0)
            .map_err(|_| "无法使用 XTEST")?
            .check()
            .map_err(|_| "X11 拒绝输入".into())
    };
    match action {
        Action::Clipboard(text) => super::clipboard(text),
        Action::Mouse(x, y, op) => {
            input(
                MOTION_NOTIFY_EVENT,
                0,
                i16::try_from(x).map_err(|_| "X 坐标过大")?,
                i16::try_from(y).map_err(|_| "Y 坐标过大")?,
            )?;
            let (button, count) = match op {
                Mouse::Move => return Ok(()),
                Mouse::Click(button, count) => (
                    match button {
                        "right" => 3,
                        "middle" => 2,
                        _ => 1,
                    },
                    u32::from(count),
                ),
                Mouse::Scroll(n) => (if n > 0 { 4 } else { 5 }, n.unsigned_abs()),
            };
            for _ in 0..count {
                input(BUTTON_PRESS_EVENT, button, 0, 0)?;
                input(BUTTON_RELEASE_EVENT, button, 0, 0)?;
            }
            Ok(())
        }
        _ => {
            // Translate with the active X keyboard map. Never alter the
            // user's keymap or fall back to clipboard-based text injection.
            let first = setup.min_keycode;
            let table = c
                .get_keyboard_mapping(first, setup.max_keycode - first + 1)
                .map_err(|_| "无法查询键盘布局")?
                .reply()
                .map_err(|_| "无法查询键盘布局")?;
            let width = usize::from(table.keysyms_per_keycode).max(1);
            let lookup = |sym, level| {
                table
                    .keysyms
                    .chunks(width)
                    .position(|keys| keys.get(level) == Some(&sym))
                    .map(|i| first + i as u8)
            };
            let mut chords = Vec::new();
            if let Action::Key(names) = action {
                let keys = names
                    .iter()
                    .map(|s| {
                        lookup(symbol(s)?, 0).ok_or_else(|| "当前键盘布局不支持该按键".to_owned())
                    })
                    .collect::<Result<Vec<_>>>()?;
                chords.push(keys);
            } else if let Action::Text(text) = action {
                for ch in text.chars() {
                    let sym = match ch {
                        '\n' => 0xff0d,
                        '\t' => 0xff09,
                        _ if ch as u32 <= 255 => ch as u32,
                        _ => 0x01000000 | ch as u32,
                    };
                    if let Some(key) = lookup(sym, 0) {
                        chords.push(vec![key]);
                    } else if let Some(key) = lookup(sym, 1) {
                        chords.push(vec![lookup(0xffe1, 0).ok_or("无法找到 Shift 键")?, key]);
                    } else {
                        return Err("当前 X11 键盘布局无法输入该字符".into());
                    }
                }
            }
            for chord in chords {
                let mut held = Vec::new();
                let mut ok = true;
                for code in chord {
                    if input(KEY_PRESS_EVENT, code, 0, 0).is_err() {
                        ok = false;
                        break;
                    }
                    held.push(code);
                }
                for code in held.into_iter().rev() {
                    ok &= input(KEY_RELEASE_EVENT, code, 0, 0).is_ok();
                }
                if !ok {
                    return Err("X11 拒绝键盘输入".into());
                }
            }
            Ok(())
        }
    }
}
