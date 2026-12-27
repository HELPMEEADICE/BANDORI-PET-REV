use super::*;
use windows::Win32::{
    Foundation::POINT,
    UI::{Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
};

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

pub(super) fn apply(action: Action<'_>, expected: Option<&Layout>) -> Result<()> {
    pet_screen::with_physical_pixels(|| apply_physical(action, expected)).map_err(screen_error)?
}

fn apply_physical(action: Action<'_>, expected: Option<&Layout>) -> Result<()> {
    let mut position = POINT::default();
    // SAFETY: position lives for the duration of the call. Only the Escape
    // stop condition is checked, never the content of user keyboard input.
    unsafe {
        GetCursorPos(&mut position).map_err(|_| "无法确认当前光标位置")?;
        if GetAsyncKeyState(VK_ESCAPE.0 as i32) < 0
            || current_layout(expected)?
                .bounds
                .corner(position.x, position.y)
        {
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
