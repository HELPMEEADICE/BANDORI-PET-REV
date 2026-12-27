//! Use the macOS main display and its logical coordinates, including Retina
//! pixel scaling. The OS must already grant capture and Accessibility.
use super::*;
use core_graphics::{
    event::*,
    event_source::{CGEventSource, CGEventSourceStateID},
    geometry::CGPoint,
};

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGPreflightPostEventAccess() -> bool;
}

fn keycode(name: &str) -> Result<u16> {
    let code = match name {
        "enter" | "return" => KeyCode::RETURN,
        "tab" => KeyCode::TAB,
        "esc" | "escape" => KeyCode::ESCAPE,
        "space" => KeyCode::SPACE,
        "backspace" => KeyCode::DELETE,
        "delete" | "del" => KeyCode::FORWARD_DELETE,
        "home" => KeyCode::HOME,
        "end" => KeyCode::END,
        "pageup" | "pgup" => KeyCode::PAGE_UP,
        "pagedown" | "pgdn" => KeyCode::PAGE_DOWN,
        "left" => KeyCode::LEFT_ARROW,
        "right" => KeyCode::RIGHT_ARROW,
        "up" => KeyCode::UP_ARROW,
        "down" => KeyCode::DOWN_ARROW,
        _ if name.len() == 1 => "asdfhgzxcv bqweryt123465=97-80]ou[ip lj'k;\\,/nm."
            .find(name)
            .ok_or("不支持的快捷键")? as u16,
        _ => return Err("不支持的快捷键".into()),
    };
    Ok(code)
}

pub(super) fn apply(action: Action<'_>, expected: Option<&Layout>) -> Result<()> {
    if let Action::Clipboard(text) = action {
        return super::clipboard(text);
    }
    // SAFETY: this read-only OS permission check takes no parameters.
    if !unsafe { CGPreflightPostEventAccess() } {
        return Err("请先在系统设置授予辅助功能权限".into());
    }
    let source =
        CGEventSource::new(CGEventSourceStateID::HIDSystemState).map_err(|_| "无法打开桌面输入")?;
    let pos = CGEvent::new(source.clone())
        .map_err(|_| "无法读取光标位置")?
        .location();
    if current_layout(expected)?
        .bounds
        .corner(pos.x as i32, pos.y as i32)
    {
        return Err("已触发桌面操作紧急停止".into());
    }
    let post = |event: CGEvent| event.post(CGEventTapLocation::HID);
    let key = |code, down| {
        CGEvent::new_keyboard_event(source.clone(), code, down).map_err(|_| "无法创建按键事件")
    };
    match action {
        Action::Mouse(x, y, op) => {
            let pt = CGPoint::new(x.into(), y.into());
            let mouse = |kind, button| {
                CGEvent::new_mouse_event(source.clone(), kind, pt, button)
                    .map_err(|_| "无法创建鼠标事件")
            };
            post(mouse(CGEventType::MouseMoved, CGMouseButton::Left)?);
            match op {
                Mouse::Move => (),
                Mouse::Scroll(n) => post(
                    CGEvent::new_scroll_event(source.clone(), ScrollEventUnit::LINE, 1, n, 0, 0)
                        .map_err(|_| "无法滚动")?,
                ),
                Mouse::Click(button, count) => {
                    let (btn, down, up) = match button {
                        "right" => (
                            CGMouseButton::Right,
                            CGEventType::RightMouseDown,
                            CGEventType::RightMouseUp,
                        ),
                        "middle" => (
                            CGMouseButton::Center,
                            CGEventType::OtherMouseDown,
                            CGEventType::OtherMouseUp,
                        ),
                        _ => (
                            CGMouseButton::Left,
                            CGEventType::LeftMouseDown,
                            CGEventType::LeftMouseUp,
                        ),
                    };
                    for n in 1..=count {
                        for event in [mouse(down, btn)?, mouse(up, btn)?] {
                            event.set_integer_value_field(
                                EventField::MOUSE_EVENT_CLICK_STATE,
                                n.into(),
                            );
                            post(event);
                        }
                    }
                }
            }
        }
        Action::Key(names) => {
            let (last, mods) = names.split_last().ok_or("缺少按键")?;
            let code = keycode(last)?;
            let mut flags = CGEventFlags::empty();
            for name in mods {
                flags |= match *name {
                    "cmd" | "command" => CGEventFlags::CGEventFlagCommand,
                    "alt" | "option" => CGEventFlags::CGEventFlagAlternate,
                    "ctrl" | "control" => CGEventFlags::CGEventFlagControl,
                    "shift" => CGEventFlags::CGEventFlagShift,
                    _ => return Err("不支持的修饰键".into()),
                };
            }
            for event in [key(code, true)?, key(code, false)?] {
                event.set_flags(flags);
                post(event);
            }
        }
        Action::Text(text) => {
            for ch in text.chars() {
                for event in [key(0, true)?, key(0, false)?] {
                    event.set_string(&ch.to_string());
                    post(event);
                }
            }
        }
        Action::Clipboard(_) => unreachable!(),
    }
    Ok(())
}
