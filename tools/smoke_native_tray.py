"""Windows Explorer tray recovery probe without GPU input or global hotkeys.

Build bandori-host and its runtime_peer example first. The only icon modified
by this process belongs to the fresh owner in our temporary installation.
"""
import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

import psutil

from smoke_native_tray_clicks import Icon as TrayIcon

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.native_runtime import Host, install  # noqa: E402
from tools.smoke_native_recovery import until, windows  # noqa: E402


def exercise(host):
    # The V1 layout ends after the first 64 tip characters.
    class Icon(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON), ("szTip", wintypes.WCHAR * 64),
        ]

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.RegisterWindowMessageW.argtypes = (wintypes.LPCWSTR,)
    user.PostMessageW.argtypes = wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.Shell_NotifyIconW.argtypes = wintypes.DWORD, ctypes.POINTER(Icon)
    pet = host.pet()
    handle, = until("owned tray window", lambda: windows(host.proc.pid, tray=True))
    icon = Icon(ctypes.sizeof(Icon), handle, 1)

    def notify(action):
        if host.proc.poll() is not None or handle not in windows(host.proc.pid, tray=True):
            raise RuntimeError("Test owner no longer owns this tray window")
        return bool(shell.Shell_NotifyIconW(action, ctypes.byref(icon)))

    def registered():
        return notify(1)  # NIM_MODIFY without any flags

    until("initial registration", registered)
    for event in ("TaskbarCreated", "timer"):
        assert notify(2) and not registered(), "NIM_DELETE did not remove the test icon"
        start = time.monotonic()
        if event == "TaskbarCreated":
            message = user.RegisterWindowMessageW(event)
            assert message and user.PostMessageW(handle, message, 0, 0)
        until(f"icon via {event}", registered, timeout=2 if event == "TaskbarCreated" else 8)
        assert host.pet() == pet
        print("OK", event, round((time.monotonic() - start) * 1000), "ms", flush=True)
    for flag in (True, False):
        host.call("config.patch", changes={"revue_theme": flag})
        assert host.saved()["revue_theme"] is flag
    assert registered()
    assert not any("failed to load tray image" in msg for msg in host.errors)
    tray = TrayIcon(psutil.Process(host.proc.pid))
    tray.click("sent", right=True)
    until("tray menu", tray.popup, timeout=3)
    try:
        assert notify(2) and not registered()
        host.call("config.patch", changes={"language": "ja"})
        # Let TrackPopupMenu dispatch the update before dismissing the menu.
        time.sleep(.15)
        assert tray.popup(), "config refresh closed the menu prematurely"
    finally:
        user.PostMessageW(handle, 0x1F, 0, 0)
    until("menu dismissed", lambda: not tray.popup(), timeout=2)
    until("update while menu open", registered, timeout=1)
    tray.click("sent", right=True)
    until("tray menu before hotkey", tray.popup, timeout=3)
    # Post a toggle to our window only. Do not register or generate keys.
    assert user.PostMessageW(handle, 0x312, 3, 0)
    until("hotkey while menu open", lambda: host.saved().get("hide_live2d_model") is True, timeout=2)
    until("hotkey dismissed menu", lambda: not tray.popup(), timeout=2)
    print("OK update and hotkey across popup", flush=True)
    tray.click("sent", right=True)
    until("open popup at shutdown", tray.popup, timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Requires an interactive Windows Explorer session")
    with tempfile.TemporaryDirectory(prefix="Bandori 托盘 + ") as tmp:
        root = install(Path(tmp))
        for name in ("logo.ico", "band_logo/revue_starlight.png"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, root / name)
        host = Host(root, tray=True, program=args.program.resolve(strict=True) if args.program else None)
        try:
            exercise(host)
        finally:
            host.stop()
            print("OK tray stopped", flush=True)


if __name__ == "__main__":
    main()
