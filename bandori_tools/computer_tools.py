import ctypes
import os
import threading
import time
from bandori_llm import native
import weakref

from bandori_platform.capture_safety import check_capture_safety
from bandori_platform.screen_capture import _int, capture_snapshot, resolve_point, with_physical_pixels
from bandori_tools.tool_arguments import parse_tool_arguments
from bandori_llm.vision_fallback import analyze_images_with_aux_model


_TOOL_PREFIX = "computer_"
_MAX_TYPE_CHARS = 2000
_TYPE_CHUNK_SIZE = 50


_SCREEN_KEYS = (
    "computer_use_enabled", "computer_use_allow_screenshot", "computer_use_send_screenshots",
    "computer_use_max_screenshot_width", "llm_aux_vision_fallback_enabled", "llm_aux_model_id",
    "llm_aux_api_url", "llm_api_url", "llm_model_id",
)


def _permissions(config):
    return tuple(config.get(key) for key in _SCREEN_KEYS)


class ComputerSession:
    """Request-local state, shared by shallow copies made during tool rounds."""

    def __init__(self, source, worker=None):
        self.source = source
        self.worker = weakref.ref(worker) if worker is not None else None
        self.pending = False
        self.permissions = _permissions(source)
        self.snapshot = None
        self.has_observations = False
        self.needs_capture = False
        self.lock = threading.Lock()

    def _authorized(self, config, capture):
        event = config.get("_cancel_event")
        if event is not None and event.is_set():
            raise InterruptedError
        if (not config.get("computer_use_enabled")
                or self.permissions != _permissions(self.source)
                or self.permissions != _permissions(config)
                or ((capture or self.has_observations) and not config.get("computer_use_allow_screenshot", True))):
            raise PermissionError("Computer Use authorization changed.")

    def check(self, config, *, capture=False):
        self._authorized(config, capture)
        if capture or self.has_observations:
            if not check_capture_safety().allowed:
                raise PermissionError("Screen capture unavailable.")
            self._authorized(config, capture)

    def verify_observations(self, config):
        if self.has_observations:
            self.check(config)
            self.pending = False


def _session(config):
    # Standalone tool callers can reuse their own request config. The stream
    # workers explicitly create a new session even for identical settings.
    session = config.get("_computer_session")
    if session is None:
        return config.setdefault("_computer_session", ComputerSession(config))
    if session.worker is None and session.source is not config:
        # A shallow copy of a standalone caller's options begins a new request.
        config["_computer_session"] = session = ComputerSession(config)
    return session


def _mouse_point(config, arguments):
    session = _session(config)
    session.check(config)
    if session.pending:
        raise RuntimeError("Wait for the screenshot before moving the mouse.")
    if session.needs_capture:
        raise RuntimeError("Take a new screenshot before moving the mouse.")
    sx, sy = arguments.get("x"), arguments.get("y")
    if type(sx) is not int or type(sy) is not int:
        raise ValueError("Expected integer coordinates.")
    try:
        x, y = resolve_point(sx, sy, session.snapshot)
    except (ValueError, OverflowError):
        raise ValueError("Invalid coordinates.") from None
    except RuntimeError:
        session.needs_capture = True
        raise RuntimeError("Desktop unavailable or changed. Take a new screenshot.") from None
    session.check(config)
    _require(session.source, "computer_use_allow_mouse", "mouse control")
    return sx, sy, x, y


def computer_tools(config: dict) -> list[dict]:
    if not bool(config.get("computer_use_enabled", False)):
        return []
    tools = []
    if bool(config.get("computer_use_allow_screenshot", True)):
        tools.append(_tool(
            "computer_screenshot",
            "Capture the current desktop screen. Use this before deciding where to click, move, type, or inspect the UI.",
            {},
        ))
    if bool(config.get("computer_use_allow_mouse", False)):
        tools.extend([
            _tool(
                "computer_move",
                "Move the mouse pointer. Use coordinates from the latest screenshot image; the app maps them to real desktop coordinates.",
                {
                    "x": {"type": "integer", "description": "X coordinate in pixels on the latest screenshot image."},
                    "y": {"type": "integer", "description": "Y coordinate in pixels on the latest screenshot image."},
                },
                ["x", "y"],
            ),
            _tool(
                "computer_click",
                "Click at a point from the latest screenshot image. Use this when the user asks to press, tap, choose, open, close, or interact with something on screen.",
                {
                    "x": {"type": "integer", "description": "X coordinate in pixels on the latest screenshot image."},
                    "y": {"type": "integer", "description": "Y coordinate in pixels on the latest screenshot image."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                },
                ["x", "y"],
            ),
            _tool(
                "computer_double_click",
                "Double-click at a point from the latest screenshot image.",
                {
                    "x": {"type": "integer", "description": "X coordinate in pixels on the latest screenshot image."},
                    "y": {"type": "integer", "description": "Y coordinate in pixels on the latest screenshot image."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                },
                ["x", "y"],
            ),
            _tool(
                "computer_scroll",
                "Scroll at a point from the latest screenshot image.",
                {
                    "x": {"type": "integer", "description": "X coordinate in pixels on the latest screenshot image."},
                    "y": {"type": "integer", "description": "Y coordinate in pixels on the latest screenshot image."},
                    "delta": {"type": "integer", "description": "Positive scrolls up, negative scrolls down."},
                },
                ["x", "y", "delta"],
            ),
        ])
    if bool(config.get("computer_use_allow_keyboard", False)):
        tools.extend([
            _tool(
                "computer_type",
                "Type text into the active focused UI element.",
                {"text": {"type": "string", "description": "Text to type."}},
                ["text"],
            ),
            _tool(
                "computer_key",
                "Press a key or shortcut. Examples: enter, esc, ctrl+l, ctrl+shift+s.",
                {"keys": {"type": "string", "description": "Key name or shortcut."}},
                ["keys"],
            ),
        ])
    if bool(config.get("computer_use_allow_clipboard", False)):
        tools.append(_tool(
            "computer_set_clipboard",
            "Set the system clipboard text. This does not paste automatically.",
            {"text": {"type": "string", "description": "Text to place on the clipboard."}},
            ["text"],
        ))
    if bool(config.get("computer_use_allow_wait", True)):
        tools.append(_tool(
            "computer_wait",
            "Wait for the UI to settle.",
            {"seconds": {"type": "number", "description": "Seconds to wait, from 0.1 to 10."}},
        ))
    return tools


def is_computer_tool_name(name: str) -> bool:
    return str(name or "").startswith(_TOOL_PREFIX)


def run_computer_tool(name: str, arguments, config: dict) -> dict:
    arguments = parse_tool_arguments(arguments)
    if not bool(config.get("computer_use_enabled", False)):
        return _result("Computer Use is disabled in settings.")
    cancel_event = config.get("_cancel_event")
    if cancel_event is not None and cancel_event.is_set():
        return _result("Computer tool call cancelled.")

    try:
        if name == "computer_screenshot":
            return _screenshot_result(config, "Screenshot captured.")
        if name in ("computer_move", "computer_click", "computer_double_click", "computer_scroll"):
            _require(config, "computer_use_allow_mouse", "mouse control")
            with _session(config).lock:
                sx, sy, x, y = _mouse_point(config, arguments)
                if name == "computer_move":
                    with_physical_pixels(lambda: _mouse_move(x, y))
                    text = _mapped_action_text("Mouse moved", sx, sy, x, y)
                elif name == "computer_scroll":
                    delta = _int(arguments.get("delta"))
                    with_physical_pixels(lambda: _scroll(x, y, delta))
                    text = f"{_mapped_action_text('Scrolled', sx, sy, x, y)} Delta: {delta}."
                else:
                    double = name == "computer_double_click"
                    button = str(arguments.get("button", "left") or "left")
                    with_physical_pixels(lambda: _click(x, y, button, clicks=2 if double else 1))
                    text = _mapped_action_text("Double-clicked" if double else "Clicked", sx, sy, x, y)
            return _after_action(config, text)
        if name == "computer_type":
            _require(config, "computer_use_allow_keyboard", "keyboard input")
            raw_text = str(arguments.get("text", "") or "")
            text = raw_text[:_MAX_TYPE_CHARS]
            _type_text(text, cancel_event=cancel_event)
            suffix = " Input was truncated to the safety limit." if len(raw_text) > len(text) else ""
            return _after_action(config, f"Typed {len(text)} characters.{suffix}")
        if name == "computer_key":
            _require(config, "computer_use_allow_keyboard", "keyboard input")
            keys = str(arguments.get("keys", "") or "").strip()
            _press_keys(keys)
            return _after_action(config, f"Pressed key: {keys}.")
        if name == "computer_set_clipboard":
            _require(config, "computer_use_allow_clipboard", "clipboard write")
            text = str(arguments.get("text", "") or "")
            _set_clipboard(text)
            return _result(f"Clipboard updated with {len(text)} characters.")
        if name == "computer_wait":
            _require(config, "computer_use_allow_wait", "wait")
            seconds = max(0.1, min(10.0, float(arguments.get("seconds", 2) or 2)))
            if cancel_event is not None:
                if cancel_event.wait(seconds):
                    return _result("Computer wait cancelled.")
            else:
                time.sleep(seconds)
            return _after_action(config, f"Waited {seconds:.1f} seconds.")
        return _result(f"Unsupported computer tool: {name}")
    except InterruptedError:
        return _result("Computer tool call cancelled.")
    except Exception as exc:
        return _result(f"Computer tool failed: {exc}")


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    schema = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema,
        },
    }


def _result(content: str, extra_messages: list[dict] | None = None) -> dict:
    return {"content": content, "extra_messages": extra_messages or []}


def _after_action(config: dict, content: str) -> dict:
    if bool(config.get("computer_use_send_screenshots", True)) and bool(config.get("computer_use_allow_screenshot", True)):
        return _screenshot_result(config, content)
    return _result(content)


class _VisionRequest:
    def __init__(self, session, config):
        self.session, self.config = session, config

    def open_url(self, request, *, timeout):
        self.session.check(self.config, capture=True)
        if self.session.worker is not None:
            worker = self.session.worker()
            if worker is None:
                raise InterruptedError
            return worker._open_response(request, timeout)
        return native.open_request(request, timeout=timeout)

    def _release_response(self, response):
        if self.session.worker is not None:
            worker = self.session.worker()
            if worker is not None:
                worker._release_response(response)
        self.session.check(self.config, capture=True)


def _screenshot_result(config: dict, content: str) -> dict:
    if not bool(config.get("computer_use_allow_screenshot", True)):
        return _result(content + " Screenshot capture is disabled.")
    session = _session(config)
    with session.lock:
        session.needs_capture = True
        session.snapshot = None
        limit = _int(config.get("computer_use_max_screenshot_width", 1280))
        data_url, snapshot = capture_snapshot(limit, before_grab=lambda: session.check(config, capture=True))
        session.check(config, capture=True)
        result = _observation(config, content, session, data_url, snapshot)
        session.check(config, capture=True)
        session.snapshot = snapshot
        session.needs_capture = False
        session.has_observations = True
        session.pending = session.worker is not None
        return result


def _observation(config, content, session, data_url, snapshot):
    width, height = snapshot.output
    _, _, desktop_width, desktop_height = snapshot.desktop
    coord_hint = (
        f"Latest screenshot image is {width}x{height}; real desktop coordinate space is "
        f"{desktop_width}x{desktop_height}. When calling mouse tools, use the screenshot image coordinates; "
        "the app maps them to the real desktop."
    )
    if bool(config.get("llm_aux_vision_fallback_enabled", False)) and str(config.get("llm_aux_model_id", "") or "").strip():
        try:
            aux_api_url = str(config.get("llm_aux_api_url", "") or "").strip() or str(config.get("llm_api_url", "") or "")
            aux_api_key = str(config.get("llm_aux_api_key", "") or "").strip() or str(config.get("llm_api_key", "") or "")
            summary = analyze_images_with_aux_model(
                aux_api_url,
                aux_api_key,
                str(config.get("llm_aux_model_id", "") or "").strip()
                or str(config.get("llm_model_id", "") or "").strip(),
                [data_url],
                "请观察这张桌面截图，提取下一步操作所需的信息。",
                config.get("llm_aux_enable_thinking", None),
                worker=_VisionRequest(session, config),
            )
            if summary:
                return _result(f"{content} {coord_hint}\n\nFast vision observation:\n{summary}")
        except InterruptedError:
            raise
        except Exception:
            pass
        raise RuntimeError("Fast vision fallback failed.") from None
    message = {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": (
                    "Computer Use screenshot after the last action. "
                    f"{coord_hint} "
                    "Use the image to decide the next UI step. Do not mention tool internals unless the user asked."
                ),
            },
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }
    return _result(f"{content} {coord_hint}", [message])


def _require(config: dict, key: str, label: str):
    if not bool(config.get(key, False)):
        raise PermissionError(f"{label} is disabled in Computer Use settings")


def _mapped_action_text(action: str, screenshot_x: int, screenshot_y: int, desktop_x: int, desktop_y: int) -> str:
    if (screenshot_x, screenshot_y) == (desktop_x, desktop_y):
        return f"{action} at ({desktop_x}, {desktop_y})."
    return (
        f"{action} at screenshot ({screenshot_x}, {screenshot_y}), "
        f"mapped to desktop ({desktop_x}, {desktop_y})."
    )


def _pyautogui():
    try:
        import pyautogui
    except Exception as exc:
        raise RuntimeError(
            "pyautogui is required for keyboard actions. Run: pip install -r requirements.txt"
        ) from exc
    pyautogui.PAUSE = 0.05
    pyautogui.FAILSAFE = True
    return pyautogui


def _mouse_move(x: int, y: int):
    try:
        _pyautogui().moveTo(x, y)
    except RuntimeError:
        if not _win32_mouse_move(x, y):
            raise


def _click(x: int, y: int, button: str, clicks: int = 1):
    button = button if button in {"left", "right", "middle"} else "left"
    try:
        _pyautogui().click(x=x, y=y, clicks=max(1, clicks), button=button)
    except RuntimeError:
        if not _win32_click(x, y, button, clicks=max(1, clicks)):
            raise


def _scroll(x: int, y: int, delta: int):
    try:
        pg = _pyautogui()
        pg.moveTo(x, y)
        pg.scroll(delta)
    except RuntimeError:
        if not _win32_scroll(x, y, delta):
            raise


def _type_text(text: str, cancel_event=None):
    keyboard = _pyautogui()
    for offset in range(0, len(text), _TYPE_CHUNK_SIZE):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Computer typing cancelled")
        keyboard.write(text[offset:offset + _TYPE_CHUNK_SIZE], interval=0.01)


def _press_keys(keys: str):
    pg = _pyautogui()
    parts = [part.strip().lower() for part in _re_split_keys(keys) if part.strip()]
    if not parts:
        return
    if len(parts) == 1:
        pg.press(parts[0])
    else:
        pg.hotkey(*parts)


def _re_split_keys(keys: str) -> list[str]:
    return str(keys or "").replace("+", " ").split()


def _set_clipboard(text: str):
    try:
        import pyperclip
    except Exception as exc:
        raise RuntimeError("pyperclip is required for clipboard access") from exc
    # Avoid accidentally leaking huge data through the system clipboard.
    pyperclip.copy(text[:100_000])


def _win32_mouse_move(x: int, y: int) -> bool:
    if os.name != "nt":
        return False
    return bool(ctypes.windll.user32.SetCursorPos(int(x), int(y)))


def _win32_click(x: int, y: int, button: str, clicks: int = 1) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    down, up = {
        "left": (0x0002, 0x0004),
        "right": (0x0008, 0x0010),
        "middle": (0x0020, 0x0040),
    }.get(button, (0x0002, 0x0004))
    for _ in range(max(1, int(clicks))):
        user32.mouse_event(down, 0, 0, 0, 0)
        user32.mouse_event(up, 0, 0, 0, 0)
    return True


def _win32_scroll(x: int, y: int, delta: int) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    user32.mouse_event(0x0800, 0, 0, int(delta) * 120, 0)
    return True
