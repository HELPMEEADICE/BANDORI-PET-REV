"""Read the host's startup snapshot. Explicit offline edits are Windows-only."""
import ntpath
import os
import subprocess
import sys

from bandori_core.app_info import APP_NAME
from bandori_core.host_program import host_program
from bandori_core.process_utils import app_base_dir


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_RUN_VALUE = APP_NAME


def is_supported() -> bool:
    return sys.platform == "win32" or os.environ.get("BANDORI_STARTUP_ENABLED") in ("0", "1")


def startup_command() -> str:
    return subprocess.list2cmdline([str(host_program(app_base_dir()))])


def _winreg():
    import winreg

    return winreg


def current_startup_command() -> str:
    if sys.platform != "win32" or os.environ.get("BANDORI_STARTUP_ENABLED") in ("0", "1"):
        return ""
    try:
        winreg = _winreg()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, APP_RUN_VALUE)
            return value.strip() if kind == winreg.REG_SZ and isinstance(value, str) else ""
    except OSError:
        return ""


def is_startup_enabled() -> bool:
    managed = os.environ.get("BANDORI_STARTUP_ENABLED")
    if managed in ("0", "1"):
        return managed == "1"
    current = current_startup_command()
    return bool(current) and _owns_command(current)


def _owns_command(current):
    expected = ntpath.normcase(startup_command().strip('"'))
    return ntpath.normcase(current.strip()) in (expected, f'"{expected}"')


def set_startup_enabled(enabled: bool) -> None:
    if os.environ.get("BANDORI_STARTUP_ENABLED") in ("0", "1"):
        raise RuntimeError("Startup is managed by the Rust host.")
    if sys.platform != "win32":
        raise RuntimeError("Auto start is only supported on Windows.")
    winreg = _winreg()

    open_key = winreg.CreateKeyEx if enabled else winreg.OpenKey
    try:
        handle = open_key(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE)
    except FileNotFoundError:
        if enabled:
            raise
        return
    with handle as key:
        try:
            value, kind = winreg.QueryValueEx(key, APP_RUN_VALUE)
        except FileNotFoundError:
            if enabled:
                winreg.SetValueEx(key, APP_RUN_VALUE, 0, winreg.REG_SZ, startup_command())
            return
        if kind != winreg.REG_SZ or not isinstance(value, str) or not _owns_command(value):
            if enabled:
                raise FileExistsError("A custom startup command already exists.")
            return
        if not enabled:
            try:
                winreg.DeleteValue(key, APP_RUN_VALUE)
            except FileNotFoundError:
                pass
