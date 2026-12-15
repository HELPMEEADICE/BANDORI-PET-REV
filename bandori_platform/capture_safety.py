"""Positive, per-capture evidence; desktop activity classification is not a lock probe."""

import ctypes as C
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Safety:
    state: str
    reason: str

    @property
    def allowed(self):
        return self.state in ("safe", "legacy_unverified")


def _windows():
    from ctypes import wintypes as W

    class Level1(C.Structure):
        _fields_ = [
            ("session", W.DWORD),
            ("state", C.c_int),
            ("flags", W.LONG),
            ("station", W.WCHAR * 33),
            ("user", W.WCHAR * 21),
            ("domain", W.WCHAR * 18),
            ("times", C.c_int64 * 5),
            ("counters", W.DWORD * 6),
        ]

    class Data(C.Union):
        _fields_ = [("level1", Level1)]

    class Info(C.Structure):
        _fields_ = [("level", W.DWORD), ("data", Data)]

    wts, user = C.windll.wtsapi32, C.windll.user32
    query = wts.WTSQuerySessionInformationW
    query.argtypes = [W.HANDLE, W.DWORD, C.c_int, C.POINTER(C.c_void_p), C.POINTER(W.DWORD)]
    query.restype = W.BOOL
    free = wts.WTSFreeMemory
    free.argtypes, free.restype = [C.c_void_p], None
    buf, size = C.c_void_p(), W.DWORD()
    if not query(None, 0xFFFFFFFF, 25, C.byref(buf), C.byref(size)):
        return Safety("unknown", "session")
    try:
        if size.value < C.sizeof(Info) or not buf.value:
            return Safety("unknown", "session")
        info = Info.from_address(buf.value)
        if info.level != 1 or info.data.level1.flags not in (0, 1):
            return Safety("unknown", "session")
        unlocked = int(sys.getwindowsversion()[:2] != (6, 1))
        if info.data.level1.state != 0 or info.data.level1.flags != unlocked:
            return Safety("unsafe", "locked")
    finally:
        free(buf)
    open_desktop = user.OpenInputDesktop
    open_desktop.argtypes, open_desktop.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    close = user.CloseDesktop
    close.argtypes, close.restype = [W.HANDLE], W.BOOL
    name = user.GetUserObjectInformationW
    name.argtypes = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)]
    name.restype = W.BOOL
    handle = open_desktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not handle:
        return Safety("unknown", "input_desktop")
    try:
        value = C.create_unicode_buffer(256)
        if not name(handle, 2, value, C.sizeof(value), C.byref(size)) or not value.value:
            return Safety("unknown", "input_desktop")
        return (
            Safety("safe", "") if value.value.casefold() == "default" else Safety("unsafe", "secure_desktop")
        )
    finally:
        close(handle)


def install_resume_filter(app, on_resume):
    from PySide6.QtCore import QAbstractNativeEventFilter
    from ctypes.wintypes import MSG

    class ResumeFilter(QAbstractNativeEventFilter):
        def nativeEventFilter(self, event_type, message):
            if bytes(event_type) == b"windows_generic_MSG":
                msg = MSG.from_address(int(message))
                if msg.message == 0x218 and msg.wParam == 0x12:  # PBT_APMRESUMEAUTOMATIC
                    on_resume()
            return False, 0

    listener = ResumeFilter()
    app.installNativeEventFilter(listener)
    return listener


def check_capture_safety():
    try:
        if sys.platform == "win32":
            return _windows()
        if sys.platform in ("linux", "darwin"):
            return Safety("legacy_unverified", "no_windows_gate")
        return Safety("unsupported", "platform")
    except (ImportError, OSError, RuntimeError, AttributeError, ValueError, TypeError):
        return Safety("unknown", "probe")
