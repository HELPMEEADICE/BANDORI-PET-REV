"""Keep consent checks in the caller and pixel buffers in pet-screen."""
import os
import threading

_SCREENSHOT_LOCK = threading.Lock()


def _native():
    try:
        from bandori_core import _pet_screen
    except ImportError:
        raise RuntimeError("Screen capture unavailable. Build tools/build_screen.py or reinstall.") from None
    return _pet_screen


def capture_snapshot(max_width=1280, *, before_grab=None):
    """Return an encoded image and its immutable, pixel-free mapping metadata."""
    native = _native()
    limit = max(640, min(1920, _int(max_width, 1280)))
    with _SCREENSHOT_LOCK:
        if before_grab is not None:
            before_grab()
        try:
            frame = native.grab(limit)
        except Exception:
            raise RuntimeError("Screen capture unavailable") from None
    # The lock covers approval and acquisition only. Both native calls release the GIL.
    try:
        return frame.encode()
    except Exception:
        raise RuntimeError("Screen capture unavailable") from None


def capture_screenshot_data_url(max_width: int = 1280, *, before_grab=None) -> tuple[str, int, int, int, int]:
    url, snapshot = capture_snapshot(max_width, before_grab=before_grab)
    return url, *snapshot.output, *snapshot.desktop[2:]


def desktop_bounds(fallback_width: int, fallback_height: int) -> tuple[int, int, int, int]:
    try:
        return _native().desktop_bounds()
    except (RuntimeError, ValueError):
        return 0, 0, max(1, fallback_width), max(1, fallback_height)


def resolve_point(x, y, snapshot):
    return _native().resolve_point(x, y, snapshot)


def with_physical_pixels(action):
    if os.name == "nt":
        _native().with_physical_pixels(action)
    else:
        action()


def _int(value, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default
