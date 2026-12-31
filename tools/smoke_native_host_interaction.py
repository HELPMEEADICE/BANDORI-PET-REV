"""Exercise a disposable installed Rust desktop on Windows.

Uses only project assets, private config and per-window input. Run from the
repository after building the release host, renderer, radial and chat binaries.
The probe does not move the cursor, inject system keystrokes or contact an LLM.
"""
import argparse
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as win
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

import psutil
from _renderer_probe import opaque_point

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.native_runtime import Host  # noqa: E402


def wait(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.02)
    raise TimeoutError(check.__name__)


class Desktop:
    """All messages go to windows whose process identity was just checked."""

    def __init__(self):
        user = self.user = ct.WinDLL("user32", use_last_error=True)
        user.FindWindowExW.restype = win.HWND
        user.SetThreadDpiAwarenessContext.restype = win.HANDLE
        user.SendMessageTimeoutW.restype = ct.c_ssize_t
        self.previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
        if not self.previous:
            raise ct.WinError(ct.get_last_error())

    def close(self):
        self.user.SetThreadDpiAwarenessContext(win.HANDLE(self.previous))

    def hotkeys(self, *, occupied):
        # The same modifiers and virtual key cannot be registered twice.
        # No key is pressed. Release successful probes immediately, including
        # when the host unexpectedly failed to acquire its shortcut.
        for key in "89":
            acquired = self.user.RegisterHotKey(None, 913, 0x4007, ord(key))
            if acquired:
                if not self.user.UnregisterHotKey(None, 913):
                    raise ct.WinError(ct.get_last_error())
                assert not occupied, f"Ctrl+Alt+Shift+{key} missing"
            else:
                error = ct.get_last_error()
                assert occupied and error == 1409, f"Shortcut unavailable, Windows error {error}"

    def owned(self, process, hwnd):
        pid = win.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        return pid.value == process.pid and process.is_running()

    def window(self, process, name=None, *, visible=True, min_width=0):
        hwnd = win.HWND()
        while True:
            hwnd = win.HWND(self.user.FindWindowExW(None, hwnd, name, None))
            if not hwnd:
                return None
            if self.owned(process, hwnd) and (not visible or self.user.IsWindowVisible(hwnd)):
                if min_width and self.geometry(process, hwnd)[2] < min_width:
                    continue
                return hwnd

    def post(self, process, hwnd, msg, key=0, data=0):
        if not self.owned(process, hwnd):
            raise RuntimeError("Test window is no longer owned by the target child")
        if not self.user.PostMessageW(hwnd, msg, key, data):
            raise ct.WinError(ct.get_last_error())

    def geometry(self, process, hwnd):
        rect = win.RECT()
        assert self.owned(process, hwnd) and self.user.GetWindowRect(hwnd, ct.byref(rect))
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top

    def click(self, process, hwnd, x, y, *, right=False):
        down, button = (0x204, 2) if right else (0x201, 1)
        # Do the full process creation-time check once for this gesture.
        # Repeating psutil's inventory between MOVE and UP leaves enough
        # time for a real WM_MOUSELEAVE when the physical cursor is outside.
        assert process.is_running()
        pid = win.DWORD()
        for msg, key, dy in ((0x200, 0, -1), (down, button, -1),
                             (0x200, button, 0), (down + 1, 0, 0)):
            assert self.user.GetWindowThreadProcessId(hwnd, ct.byref(pid)) and pid.value == process.pid
            if not self.user.PostMessageW(hwnd, msg, key, x | ((y + dy) << 16)):
                raise ct.WinError(ct.get_last_error())

    def menu(self, process, tray, *, open_chat=False):
        # WM_APP+101 carries the Shell_NotifyIcon callback. Inspect the actual
        # popup through its owning HWND, then dismiss it without a global key.
        self.post(process, tray, 0x8000 + 101, 1, 0x205)
        try:
            popup = wait(lambda: self.window(process, "#32768"))
            handle = ct.c_size_t()
            assert self.owned(process, popup)
            assert self.user.SendMessageTimeoutW(popup, 0x1E1, 0, 0, 2, 1000, ct.byref(handle))
            menu = win.HMENU(handle.value)
            assert menu and self.user.GetMenuItemCount(menu) == 3
            labels = []
            for index in range(3):
                buf = ct.create_unicode_buffer(128)
                assert self.user.GetMenuStringW(menu, index, buf, len(buf), 0x400)
                labels.append(buf.value)
            assert labels == ["Chat", "Settings", "Exit"], labels
            if open_chat:
                # Select only the inspected first row in our own popup. A
                # global keyboard or mouse event could reach a different app.
                self.post(process, popup, 0x100, 0x28, 0x01500001)  # VK_DOWN

                def highlighted():
                    state = self.user.GetMenuState(menu, 0, 0x400)
                    return state != -1 and state & 0x80

                wait(highlighted, 2)
                self.post(process, popup, 0x100, 0x0D, 0x001C0001)  # VK_RETURN
                wait(lambda: not self.window(process, "#32768"), 3)
            return labels
        finally:
            self.post(process, tray, 0x1F)  # WM_CANCELMODE
            wait(lambda: not self.window(process, "#32768"), 3)


def install(root, args):
    binaries = {
        "BandoriPet.exe": args.host,
        "bandori-pet-native.exe": args.renderer,
        "bandori-radial.exe": args.radial,
        "chat_process.exe": args.chat,
    }
    for name, source in binaries.items():
        shutil.copy2(source, root / name)
    for name in ("logo.ico", "band.json", "outfit.json", "lang/en_US.json",
                 "events/birthday_db.json", "events/festival_db.json",
                 "models/arisa.zst", "models/anon.zst", "pixels/arisa.webp"):
        (root / name).parent.mkdir(exist_ok=True)
        shutil.copy2(ROOT / name, root / name)
    model = dict(character="arisa", costume="live_default", window_x=90, window_y=100,
                 pixel_window_x=90, pixel_window_y=100)
    cfg = dict(models=[model], character="arisa", costume="live_default", language="en_US",
               compact_ai_window_enabled=False, music_bounce_enabled=False, drag_locked=True,
               companion_enabled=False, proactive_companion_enabled=False, live2d_scale=50, fps=60,
               global_hotkeys=dict(chat="Ctrl+Alt+Shift+8", toggle="Ctrl+Alt+Shift+9", settings=""))
    (root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    return root / "BandoriPet.exe"


@contextmanager
def running(root, args):
    program = install(root, args)
    desktop = Desktop()
    try:
        desktop.hotkeys(occupied=False)
        start = time.perf_counter()
        host = Host(root, tray=True, program=program, renderer_snapshot=True)
        try:
            yield host, desktop, start
        finally:
            try:
                host.stop()
            finally:
                # Preserve a timeout as a failure but never let a failed
                # experiment keep its private installation and children alive.
                if host.proc.poll() is None:
                    host.proc.kill()
                    host.proc.wait(timeout=5)
                wait(lambda: all(not p.is_running() for p in host.children.values()))
                desktop.hotkeys(occupied=False)
                # Windows can briefly hold a file mapping after process exit.
                for path in root.glob("*.exe"):
                    deadline = time.monotonic() + 2
                    while True:
                        try:
                            path.unlink()
                            break
                        except PermissionError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(.02)
    finally:
        desktop.close()


def tree(owner, root):
    records = []
    for process in [owner, *owner.children(recursive=True)]:
        path = Path(process.exe())
        assert path.parent == root, path.name
        assert path.name in ("BandoriPet.exe", "bandori-pet-native.exe", "bandori-radial.exe", "chat_process.exe")
        modules = [Path(m.path).name.lower() for m in process.memory_maps()]
        assert not any(m.startswith(("python", "libpython", "pyside", "qt5", "qt6")) for m in modules)
        records.append(dict(name=path.name, modules=len(modules), rss=process.memory_info().rss,
                            handles=process.num_handles(), threads=process.num_threads()))
    return records


def exercise(host, desktop, start, *, right_clicks):
    owner = psutil.Process(host.proc.pid)
    pet = psutil.Process(host.pet("arisa"))
    visible = round((time.perf_counter() - start) * 1000, 3)
    report = dict(first_status_visible_ms=visible, initial=tree(owner, host.root))
    assert len(report["initial"]) == 2
    tray = wait(lambda: desktop.window(owner, "BandoriPet.Runtime.Tray", visible=False))
    desktop.hotkeys(occupied=True)
    report["tray"] = desktop.menu(owner, tray)
    for hidden in (True, False):
        desktop.post(owner, tray, 0x312, 3, (ord("9") << 16) | 7)  # WM_HOTKEY
        host.until(lambda state: bool(state["pets"][0]["visible"]) != hidden)
        assert host.saved()["hide_live2d_model"] is hidden
    assert pet.pid == host.pet("arisa")
    hwnd = wait(lambda: desktop.window(pet, min_width=100))
    # Wait for a distinct post-restore location. The previous PEER_POS can
    # outlive an in-flight display change from the tray.
    host.call("pet.control", character="arisa", command="position", data=dict(x=108, y=125))
    state = host.until(lambda s: s["pets"][0]["position"]["x"] == 108)
    position = state["pets"][0]["position"]
    # The compositor may still be processing a cursor leave from the move.
    # Ensure the restored window has had time to draw at the new location.
    time.sleep(.12)
    left, top, width, height = desktop.geometry(pet, hwnd)
    assert (left, top, width, height) == tuple(position[key] for key in ("x", "y", "w", "h"))
    x, y = opaque_point(host.root / "renderer.png", width, height)
    report["opaque_point"] = [x, y]

    def open_radial():
        desktop.click(pet, hwnd, x, y, right=True)
        process = psutil.Process(host.child("radial"))
        host.until(lambda state: "arisa" in state["radial"])
        popup = wait(lambda: desktop.window(process, "BandoriPet.Radial"))
        mx, my, side, h = desktop.geometry(process, popup)
        assert side == h and abs(mx + side // 2 - left - x) <= 1 and abs(my + h // 2 - top - y) <= 1
        return process, popup, side

    for _ in range(right_clicks - 1):
        radial, menu, _ = open_radial()
        time.sleep(.055)
        desktop.post(radial, menu, 0x100, 0x1B, 0x00010001)  # VK_ESCAPE
        host.until(lambda state: not state["radial"])
        wait(lambda: not desktop.window(radial, "BandoriPet.Radial"))
        time.sleep(.11)
    radial, menu, side = open_radial()
    time.sleep(.25)
    report["right_clicks"] = right_clicks
    report["radial_size"] = side
    desktop.click(radial, menu, side // 2, round(side * 80 / 380))
    host.until(lambda state: not state["radial"])

    def chat_window_now():
        for child in host.status()["children"]:
            if child["kind"] == "chat" and child["ready"] and not child["retired"]:
                process = host.children.get(child["pid"])
                if process is not None and (handle := desktop.window(process, min_width=101)):
                    return process, handle
        return None

    chat, chat_window = wait(chat_window_now)
    assert desktop.geometry(chat, chat_window)[2] > 100
    # The previous chat may still be exiting
    # after its HWND disappears. Never wait for process retirement here.
    desktop.post(chat, chat_window, 0x10)  # WM_CLOSE
    wait(lambda: not desktop.window(chat, min_width=101))
    desktop.post(owner, tray, 0x312, 1, (ord("8") << 16) | 7)
    old_chat_pid = chat.pid
    try:
        chat, chat_window = wait(chat_window_now)
    except TimeoutError as error:
        raise AssertionError(("Chat hotkey failed after close", old_chat_pid,
                              host.status()["children"], host.errors[-8:])) from error
    assert host.child("chat") == chat.pid
    report["quick_reopen"] = "reused" if chat.pid == old_chat_pid else "new"
    # Verify an actual menu selection after a completed close.
    desktop.post(chat, chat_window, 0x10)
    host.until(lambda s: not any(c["kind"] == "chat" for c in s["children"]))
    desktop.menu(owner, tray, open_chat=True)
    chat, chat_window = wait(chat_window_now)
    report["windows"] = tree(owner, host.root)
    host.call("models.switch", character="anon", costume="live_default")
    other = psutil.Process(host.pet("anon"))
    wait(lambda: not pet.is_running())
    assert other.pid != pet.pid and desktop.window(other)
    report["switched"] = tree(owner, host.root)
    report["ipc"] = host.call("diagnostics.ipc")
    for key in ("dropped_reliable", "event_overflow", "publish_errors", "read_errors", "rejected_route"):
        assert report["ipc"][key] == 0, report["ipc"]
    assert not any("shortcut already in use" in message for message in host.errors)
    return report


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    if os.name != "nt":
        raise SystemExit("The HWND interaction probe requires Windows")
    backend = ROOT / "native/pet_backend/target/release"
    chat = ROOT / "native/chat/target/release"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, default=backend / "BandoriPet.exe")
    parser.add_argument("--renderer", type=Path, default=backend / "bandori-pet-native.exe")
    parser.add_argument("--radial", type=Path, default=chat / "bandori-radial.exe")
    parser.add_argument("--chat", type=Path, default=chat / "bandori-chat.exe")
    parser.add_argument("--right-clicks", type=int, default=3, help="Count of separate radial opens")
    args = parser.parse_args()
    if not 1 <= args.right_clicks <= 200:
        parser.error("require 1 to 200 right clicks")
    with tempfile.TemporaryDirectory(prefix="桌宠 交互 ") as temp:
        with running(Path(temp), args) as state:
            result = exercise(*state, right_clicks=args.right_clicks)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
