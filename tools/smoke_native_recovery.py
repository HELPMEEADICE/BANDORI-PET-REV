"""Windows recovery drill for a disposable installed copy and two real Pixel windows.

The application has no diagnostic pipe or Python worker. Only this external
observer uses Python. Target selection requires the exact executable, a fresh
private --data-dir, and an owned PID. No global keyboard input is generated.
"""
import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import tempfile
import time

import psutil

if __package__:
    from .smoke_frozen_desktop import audit, pixel_fixture
    from .smoke_frozen_runtime import environment
else:
    from smoke_frozen_desktop import audit, pixel_fixture
    from smoke_frozen_runtime import environment


def until(label, check, *, timeout=16):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise TimeoutError(label)


def windows(pid, *, tray=False):
    user = ctypes.WinDLL("user32", use_last_error=True)
    visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = visitor, wintypes.LPARAM
    user.GetWindowThreadProcessId.argtypes = wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    user.GetClassNameW.argtypes = wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
    found = []

    @visitor
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            name = ctypes.create_unicode_buffer(160)
            user.GetClassNameW(hwnd, name, len(name))
            match = name.value == "BandoriPet.Runtime.Tray" if tray else user.IsWindowVisible(hwnd)
            if match:
                found.append(hwnd)
        return True

    if not user.EnumWindows(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return found


def close_tray(owner):
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.PostMessageW.argtypes = wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    handle, = windows(owner.pid, tray=True)
    if not owner.is_running() or not user.PostMessageW(handle, 0x0010, 0, 0):  # WM_CLOSE
        raise RuntimeError("Cannot close the owned tray window")
    if owner.wait(10) not in (0, None):
        raise RuntimeError("Unexpected exit code after closing the tray")


def ready(owner):
    if not owner.is_running():
        raise RuntimeError("Owner exited before both renderer windows opened")
    children = owner.children(recursive=True)
    if len(children) != 2 or not windows(owner.pid, tray=True) or not all(windows(p.pid) for p in children):
        return None
    slots = {}
    for child in children:
        args = child.cmdline()
        index = int(args[args.index("--index") + 1])
        assert args[args.index("--parent-pid") + 1] == str(owner.pid)
        assert ("--restart-command" in args) == (index == 0)
        slots[index] = child
    assert set(slots) == {0, 1}
    # There is no diagnostic pipe to query a registry. Check the OS tree.
    audit(owner, None, ["BandoriPet.exe", "bandori-pet-native.exe", "bandori-pet-native.exe"])
    return slots


def exercise(root, data):
    program = root / "BandoriPet.exe"
    env = environment(root, data)
    for key in ("BANDORI_PET_IPC_SERVER_NAME", "BANDORI_PET_ROOT", "BANDORI_PET_DATA_DIR",
                "BANDORI_PLUGIN_SAFE_MODE", "QT_QPA_PLATFORM"):
        env.pop(key, None)
    pixel_fixture(data)
    controlled = []

    def owners(*, cleanup=False):
        result = []
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").casefold() != program.name.casefold():
                continue
            try:
                if Path(p.exe()) != program:
                    continue
                args = p.cmdline()[1:]
                if "--data-dir" not in args or args[args.index("--data-dir") + 1] != str(data):
                    continue
                if p not in controlled:
                    controlled.append(p)
                result.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not cleanup and len(result) > 1:
            raise RuntimeError("More than one owner using the private test directory")
        return result

    def launch():
        proc = subprocess.Popen([program, "--data-dir", data], cwd=data, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        owner = psutil.Process(proc.pid)
        controlled.append(owner)
        assert until("isolated owner", owners) == [owner]
        return proc, owner

    def end_generation(owner, pets):
        assert owners() == [owner]
        owner.kill()
        owner.wait(5)
        assert not psutil.wait_procs(list(pets.values()), timeout=8)[1]

    try:
        proc, first = launch()
        peers = until("first desktop", lambda: ready(first))
        assert "--stdio" not in first.cmdline()
        end_generation(first, peers)
        assert proc.wait(2) != 0
        restored, = until("replacement", owners)
        assert restored.ppid() == peers[0].pid and restored.pid != first.pid
        pets = until("restored desktop", lambda: ready(restored))
        print("OK leader restored one native owner and two visible windows", flush=True)
        end_generation(restored, pets)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if owners():
                raise RuntimeError("Repeated crash within the cooldown triggered a restart")
            time.sleep(0.1)
        print("OK repeated crash did not start a third generation", flush=True)
        proc, clean = launch()
        peers = until("clean desktop", lambda: ready(clean))
        close_tray(clean)
        assert proc.wait(2) == 0 and not psutil.wait_procs(list(peers.values()), timeout=5)[1]
        time.sleep(0.5)
        assert not owners()
        assert not list(data.rglob("*.session")) and not list(data.rglob("*.shm"))
        print("OK tray shutdown reaped both pets and removed private session files", flush=True)
    finally:
        # Clean up only the verified, isolated owners and their own children.
        owners(cleanup=True)
        for owner in controlled:
            if owner.is_running():
                children = owner.children(recursive=True)
                for child in children:
                    if child.is_running():
                        child.kill()
                psutil.wait_procs(children, timeout=3)
                owner.kill()
                owner.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    root = args.directory.resolve(strict=True)
    if os.name != "nt":
        parser.error("This probe uses the Windows tray message loop")
    if (root / "config.json").exists() or (root / "data.db").exists() or any((root / "models").iterdir()):
        parser.error("Use an isolated, unconfigured release tree")
    with tempfile.TemporaryDirectory(prefix="Bandori 恢复 + space ") as tmp:
        exercise(root, Path(tmp))


if __name__ == "__main__":
    main()
