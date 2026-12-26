import ctypes
import sys

_AVAILABLE = False
_PRELOADED_SELECTORS = {}
_OBJC = None


def _init_objc():
    global _AVAILABLE, _OBJC
    if _AVAILABLE or _OBJC is not None:
        return _AVAILABLE
    if sys.platform != "darwin":
        return False
    try:
        lib = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.dylib")
        lib.objc_getClass.restype = ctypes.c_void_p
        lib.objc_getClass.argtypes = [ctypes.c_char_p]
        lib.sel_registerName.restype = ctypes.c_void_p
        lib.sel_registerName.argtypes = [ctypes.c_char_p]
        _OBJC = lib
        _AVAILABLE = True
    except Exception:
        _AVAILABLE = False
    return _AVAILABLE


def _sel(name: str):
    if name in _PRELOADED_SELECTORS:
        return _PRELOADED_SELECTORS[name]
    sel = _OBJC.sel_registerName(name.encode("utf-8"))
    _PRELOADED_SELECTORS[name] = sel
    return sel


def _send_id(receiver: int, selector: str) -> int:
    f = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    sender = ctypes.cast(_OBJC.objc_msgSend, f)
    return sender(receiver, _sel(selector))


def hide_dock_icon_if_needed():
    if sys.platform != "darwin":
        return
    hide_dock_icon()


def hide_dock_icon():
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApp, NSApplicationActivationPolicyAccessory
        NSApp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        return
    except Exception:
        pass
    if not _init_objc():
        return
    try:
        app_class = _OBJC.objc_getClass(b"NSApplication")
        if not app_class:
            return
        app = _send_id(app_class, "sharedApplication")
        if not app:
            return
        f = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)
        sender = ctypes.cast(_OBJC.objc_msgSend, f)
        sender(app, _sel("setActivationPolicy:"), 1)
    except Exception:
        pass


def activate_app_ignoring_other_apps() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        from AppKit import NSApp
        NSApp.activateIgnoringOtherApps_(True)
        return True
    except Exception:
        pass
    if not _init_objc():
        return False
    try:
        app_class = _OBJC.objc_getClass(b"NSApplication")
        if not app_class:
            return False
        app = _send_id(app_class, "sharedApplication")
        if not app:
            return False
        f = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)
        sender = ctypes.cast(_OBJC.objc_msgSend, f)
        sender(app, _sel("activateIgnoringOtherApps:"), ctypes.c_bool(True))
        return True
    except Exception:
        return False
