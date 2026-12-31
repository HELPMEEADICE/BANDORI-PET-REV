"""Interactive Windows regression for the notification area and actual Qt window.

Uses a disposable data directory. Default: exercise both Windows message
delivery paths. --explorer additionally moves the pointer and clicks ONLY
a verified, visible test icon in Explorer. Run on an idle, unlocked desktop.
"""
import argparse
import ctypes as ct
from ctypes import wintypes as win
from pathlib import Path
import os
import tempfile
import time

import psutil

from smoke_frozen_desktop import pixel_fixture
from smoke_frozen_runtime import environment
from smoke_native_host import Host, prepare
from smoke_native_recovery import until, windows


class Identifier(ct.Structure):
    _fields_ = [("cbSize", win.DWORD), ("hWnd", win.HWND), ("uID", win.UINT), ("guid", ct.c_ubyte * 16)]


class Mouse(ct.Structure):
    _fields_ = [("dx", win.LONG), ("dy", win.LONG), ("data", win.DWORD), ("flags", win.DWORD),
                ("time", win.DWORD), ("extra", ct.c_size_t)]


class Input(ct.Structure):
    _fields_ = [("kind", win.DWORD), ("mouse", Mouse)]


class Icon:
    def __init__(self, owner):
        self.owner = owner
        self.hwnd, = until("tray window", lambda: windows(owner.pid, tray=True))
        self.identifier = Identifier(ct.sizeof(Identifier), self.hwnd, 1)
        self.shell = ct.WinDLL("shell32", use_last_error=True)
        u = self.user = ct.WinDLL("user32", use_last_error=True)
        u.WindowFromPoint.restype = u.GetAncestor.restype = win.HWND
        u.GetAncestor.argtypes = win.HWND, win.UINT
        u.GetDlgCtrlID.argtypes = (win.HWND,)
        u.GetClassNameW.argtypes = win.HWND, win.LPWSTR, ct.c_int
        u.PostMessageW.argtypes = win.HWND, win.UINT, win.WPARAM, win.LPARAM
        u.SendMessageTimeoutW.argtypes = (*u.PostMessageW.argtypes, win.UINT, win.UINT, ct.POINTER(ct.c_size_t))
        u.SendMessageTimeoutW.restype = ct.c_ssize_t
        u.GetWindowRect.argtypes = win.HWND, ct.POINTER(win.RECT)
        u.ShowWindowAsync.argtypes = win.HWND, ct.c_int
        u.IsIconic.argtypes = (win.HWND,)

    def check(self):
        if not self.owner.is_running() or self.hwnd not in windows(self.owner.pid, tray=True):
            raise RuntimeError("Test tray no longer owned by original process")

    def class_name(self, hwnd):
        name = ct.create_unicode_buffer(128)
        if not self.user.GetClassNameW(hwnd, name, len(name)):
            raise ct.WinError(ct.get_last_error())
        return name.value

    def rect(self):
        self.check()
        rect = win.RECT()
        code = self.shell.Shell_NotifyIconGetRect(ct.byref(self.identifier), ct.byref(rect))
        if code not in (0, 1) or rect.right <= rect.left or rect.bottom <= rect.top:
            raise RuntimeError("Explorer cannot locate our icon")
        center = win.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        target = self.user.WindowFromPoint(center)
        area = self.class_name(self.user.GetAncestor(target, 2))
        return code, center, target, self.class_name(target), area

    def cursor(self):
        point = win.POINT()
        if not self.user.GetCursorPos(ct.byref(point)):
            raise ct.WinError(ct.get_last_error())
        return point

    def mouse(self, right):
        u = self.user
        code, point, target, cls, area = self.rect()
        if (code, cls, area) == (1, "Button", "Shell_TrayWnd") and u.GetDlgCtrlID(target) == 1502:
            # Show the Windows 10 overflow via its own button. The subsequent
            # hit test must resolve our actual icon, never the overflow toggle.
            if not u.PostMessageW(target, 0xF5, 0, 0):
                raise ct.WinError(ct.get_last_error())
            time.sleep(.3)
            code, point, target, cls, area = self.rect()
        if code or cls != "ToolbarWindow32" or area not in ("Shell_TrayWnd", "NotifyIconOverflowWindow"):
            raise RuntimeError(f"Tray unavailable or occluded ({code}, {cls}, {area})")
        original = self.cursor()
        if not u.SetCursorPos(point.x, point.y):
            raise ct.WinError(ct.get_last_error())
        try:
            time.sleep(.05)
            latest, center, current, name, parent = self.rect()
            if (latest, bytes(center), current, name, parent) != (0, bytes(point), target, cls, area):
                raise RuntimeError("Test icon moved")
            if bytes(self.cursor()) != bytes(point) or any(u.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18)):
                raise RuntimeError("User input in progress")
            down = 8 if right else 2
            events = (Input * 2)(Input(mouse=Mouse(flags=down)), Input(mouse=Mouse(flags=down * 2)))
            if u.SendInput(2, ct.byref(events), ct.sizeof(Input)) != 2:
                raise ct.WinError(ct.get_last_error())
            time.sleep(.12)
        finally:
            if bytes(self.cursor()) == bytes(point):
                u.SetCursorPos(original.x, original.y)

    def click(self, mode, *, right=False):
        self.check()
        if mode == "explorer":
            self.mouse(right)
            return
        event = 0x205 if right else 0x202
        args = self.hwnd, 0x8000 + 101, 1, event
        if mode == "posted":
            ok = self.user.PostMessageW(*args)
        else:
            # SendMessageTimeoutW bypasses the MSG returned by GetMessageW.
            ok = self.user.SendMessageTimeoutW(*args, 2, 1000, ct.byref(ct.c_size_t()))
        if not ok:
            raise ct.WinError(ct.get_last_error())

    def popup(self):
        for hwnd in windows(self.owner.pid):
            try:
                if self.class_name(hwnd) == "#32768":
                    return hwnd
            except OSError as error:
                # Popup destruction can race the gap between EnumWindows
                # and GetClassNameW. Propagate any other lookup failure.
                if error.winerror != 1400:  # ERROR_INVALID_WINDOW_HANDLE
                    raise
        return None

    def settings_window(self):
        for child in self.owner.children(recursive=True):
            for hwnd in windows(child.pid):
                rect = win.RECT()
                if (self.class_name(hwnd).startswith("Qt") and self.user.GetWindowRect(hwnd, ct.byref(rect))
                        and rect.right - rect.left >= 600 and rect.bottom - rect.top >= 300):
                    return hwnd
        return None


def run(host, mode):
    icon = Icon(host.owner)
    icon.click(mode, right=True)
    try:
        until("right click opens popup", icon.popup, timeout=3)
    finally:
        icon.check()
        icon.user.PostMessageW(icon.hwnd, 0x1F, 0, 0)
    until("popup dismissed", lambda: not icon.popup(), timeout=3)
    print("OK", mode, "right click opened native menu", flush=True)
    icon.click(mode)
    state = host.wait("settings registered", lambda s: any(
        c["kind"] == "settings" and c["ready"] for c in s["children"]))
    pid, = [c["pid"] for c in state["children"] if c["kind"] == "settings"]
    window = until("visible Qt settings", icon.settings_window)
    print("OK", mode, "left click showed Qt settings", pid, flush=True)
    icon.user.ShowWindowAsync(window, 6)  # SW_MINIMIZE
    until("minimized", lambda: icon.user.IsIconic(window), timeout=3)
    # Use a direct callback for the re-focus so it cannot target a moving icon.
    icon.click("sent")
    until("restored same settings", lambda: not icon.user.IsIconic(window) and icon.settings_window() == window)
    assert [c["pid"] for c in host.call("runtime.status")["children"] if c["kind"] == "settings"] == [pid]
    host.call("settings.close")
    host.wait("settings reaped", lambda s: not any(c["kind"] == "settings" for c in s["children"]))
    host.native()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path, required=True)
    parser.add_argument("--extensions", type=Path, help="Development .pyd directory. Omit for an installed build.")
    parser.add_argument("--explorer", action="store_true", help="Click the test icon via Windows input on an idle desktop.")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows desktop required")
    user = ct.WinDLL("user32", use_last_error=True)
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE
    previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
    if not previous:
        raise ct.WinError(ct.get_last_error())
    binary = args.program.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="Bandori 托盘事件 ") as tmp:
        folder = Path(tmp)
        if args.extensions:
            env = prepare(folder, args.extensions)
        else:
            # The install directory is read-only. Stage isolated fixtures in
            # the data directory and pass the actual installed root separately.
            env = environment(binary.parent, folder)
            pixel_fixture(folder)
        env.pop("QT_QPA_PLATFORM", None)
        host = Host(binary, folder, env, safe_mode=True, installed_root=None if args.extensions else binary.parent)
        try:
            host.wait("pet ready", lambda s: s["pets"] and all(p["position"] for p in s["pets"]))
            for mode in (["explorer"] if args.explorer else []) + ["sent", "posted"]:
                run(host, mode)
        finally:
            host.close()
            user.SetThreadDpiAwarenessContext(win.HANDLE(previous))


if __name__ == "__main__":
    main()
