use super::*;
use windows::Win32::{
    Foundation::POINT,
    Graphics::Gdi::*,
    UI::{Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
};

pub(super) fn bounds() -> Result<Bounds> {
    // SAFETY: these read-only system metrics take no pointers.
    unsafe {
        Bounds {
            left: GetSystemMetrics(SM_XVIRTUALSCREEN),
            top: GetSystemMetrics(SM_YVIRTUALSCREEN),
            width: GetSystemMetrics(SM_CXVIRTUALSCREEN) as u32,
            height: GetSystemMetrics(SM_CYVIRTUALSCREEN) as u32,
        }
    }
    .checked()
}

pub(super) fn capture(b: Bounds) -> Result<RgbImage> {
    let (w, h) = (b.width as i32, b.height as i32);
    let mut pixels = vec![0u8; w as usize * h as usize * 4];
    // SAFETY: the bitmap is detached before reading or deleting it. GetDIBits
    // writes h rows of exactly 4*w bytes into the owned top-down DIB buffer.
    unsafe {
        let screen = GetDC(None);
        if screen.0.is_null() {
            return Err("无法读取桌面".into());
        }
        let dc = CreateCompatibleDC(Some(screen));
        let bitmap = CreateCompatibleBitmap(screen, w, h);
        let result = (|| -> Result<()> {
            if dc.0.is_null() || bitmap.is_invalid() {
                return Err("无法分配桌面图像".into());
            }
            let old = SelectObject(dc, bitmap.into());
            if old.is_invalid() {
                return Err("无法选择桌面图像".into());
            }
            let copied = BitBlt(
                dc,
                0,
                0,
                w,
                h,
                Some(screen),
                b.left,
                b.top,
                SRCCOPY | CAPTUREBLT,
            );
            SelectObject(dc, old);
            copied.map_err(|_| "无法复制桌面图像")?;
            let mut info = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: w,
                    biHeight: -h,
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    ..Default::default()
                },
                ..Default::default()
            };
            if GetDIBits(
                dc,
                bitmap,
                0,
                b.height,
                Some(pixels.as_mut_ptr().cast()),
                &mut info,
                DIB_RGB_COLORS,
            ) != h
            {
                return Err("无法复制完整桌面图像".into());
            }
            Ok(())
        })();
        if !bitmap.is_invalid() {
            let _ = DeleteObject(bitmap.into());
        }
        if !dc.0.is_null() {
            let _ = DeleteDC(dc);
        }
        ReleaseDC(None, screen);
        result?;
    }
    Ok(RgbImage::from_fn(b.width, b.height, |x, y| {
        let offset = (y * b.width + x) as usize * 4;
        image::Rgb([pixels[offset + 2], pixels[offset + 1], pixels[offset]])
    }))
}

fn keycode(name: &str) -> Result<VIRTUAL_KEY> {
    Ok(match name {
        "ctrl" | "control" => VK_CONTROL,
        "alt" | "option" => VK_MENU,
        "shift" => VK_SHIFT,
        "enter" | "return" => VK_RETURN,
        "escape" | "esc" => VK_ESCAPE,
        "tab" => VK_TAB,
        "backspace" => VK_BACK,
        "space" => VK_SPACE,
        "delete" | "del" => VK_DELETE,
        "left" => VK_LEFT,
        "right" => VK_RIGHT,
        "up" => VK_UP,
        "down" => VK_DOWN,
        "home" => VK_HOME,
        "end" => VK_END,
        "pageup" | "pgup" => VK_PRIOR,
        "pagedown" | "pgdn" => VK_NEXT,
        "insert" => VK_INSERT,
        "minus" | "-" => VK_OEM_MINUS,
        "=" | "plus" => VK_OEM_PLUS,
        _ if name.len() == 1 && name.as_bytes()[0].is_ascii_alphanumeric() => {
            VIRTUAL_KEY(name.as_bytes()[0].to_ascii_uppercase() as u16)
        }
        _ => {
            let index = name
                .strip_prefix('f')
                .and_then(|s| s.parse::<u16>().ok())
                .filter(|i| (1..=12).contains(i))
                .ok_or("不支持的快捷键")?;
            VIRTUAL_KEY(VK_F1.0 + index - 1)
        }
    })
}
fn key(vk: VIRTUAL_KEY, scan: u16, flags: KEYBD_EVENT_FLAGS) -> INPUT {
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: vk,
                wScan: scan,
                dwFlags: flags,
                ..Default::default()
            },
        },
    }
}
fn mouse(flags: MOUSE_EVENT_FLAGS, delta: i32) -> INPUT {
    INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dwFlags: flags,
                mouseData: delta as u32,
                ..Default::default()
            },
        },
    }
}

pub(super) fn apply(action: Action<'_>) -> Result<()> {
    let mut position = POINT::default();
    // SAFETY: position lives for the duration of the call. Only the Escape
    // stop condition is checked, never the content of user keyboard input.
    unsafe {
        GetCursorPos(&mut position).map_err(|_| "无法确认当前光标位置")?;
        if GetAsyncKeyState(VK_ESCAPE.0 as i32) < 0 || bounds()?.corner(position.x, position.y) {
            return Err("已触发桌面操作紧急停止".into());
        }
    }
    let mut events = Vec::new();
    match action {
        Action::Clipboard(text) => return super::clipboard(text),
        Action::Mouse(x, y, operation) => {
            // SAFETY: the caller validated the virtual desktop coordinates.
            unsafe { SetCursorPos(x, y) }.map_err(|_| "无法移动鼠标")?;
            match operation {
                Mouse::Move => return Ok(()),
                Mouse::Click(button, count) => {
                    let (down, up) = match button {
                        "right" => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                        "middle" => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
                        _ => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
                    };
                    for _ in 0..count {
                        events.extend([mouse(down, 0), mouse(up, 0)])
                    }
                }
                Mouse::Scroll(delta) => events.push(mouse(MOUSEEVENTF_WHEEL, delta * 120)),
            }
        }
        Action::Text(text) => {
            for unit in text.encode_utf16() {
                events.push(key(VIRTUAL_KEY(0), unit, KEYEVENTF_UNICODE));
                events.push(key(
                    VIRTUAL_KEY(0),
                    unit,
                    KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                ));
            }
        }
        Action::Key(names) => {
            let keys = names
                .iter()
                .map(|name| keycode(name))
                .collect::<Result<Vec<_>>>()?;
            for &code in &keys {
                events.push(key(code, 0, KEYBD_EVENT_FLAGS(0)))
            }
            for &code in keys.iter().rev() {
                events.push(key(code, 0, KEYEVENTF_KEYUP))
            }
        }
    }
    // SAFETY: each union tag identifies its initialized field. Key-down and
    // matching key-up events are submitted together in a single OS batch.
    if unsafe { SendInput(&events, size_of::<INPUT>() as i32) } != events.len() as u32 {
        return Err("系统拒绝了桌面输入".into());
    }
    Ok(())
}
