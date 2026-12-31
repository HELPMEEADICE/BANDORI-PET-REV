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


def _open_run_key(access):
    winreg = _winreg()
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access)


def _winreg():
    import winreg

    return winreg


def current_startup_command() -> str:
    if not is_supported():
        return ""
    try:
        winreg = _winreg()
        with _open_run_key(winreg.KEY_READ) as key:
            value, _value_type = winreg.QueryValueEx(key, APP_RUN_VALUE)
            return str(value or "").strip()
    except OSError:
        return ""


def is_startup_enabled() -> bool:
    managed = os.environ.get("BANDORI_STARTUP_ENABLED")
    if managed in ("0", "1"):
        return managed == "1"
    current = current_startup_command()
    return bool(current) and os.path.normcase(current.strip('"')) == os.path.normcase(startup_command().strip('"'))


def repair_startup_command() -> bool:
    """Replace an enabled but stale startup command with this build's command."""
    current = current_startup_command()
    if not current:
        return False
    expected = startup_command()
    if current == expected:
        return False
    set_startup_enabled(True)
    return True


def set_startup_enabled(enabled: bool) -> None:
    if not is_supported():
        raise RuntimeError("Auto start is only supported on Windows.")
    winreg = _winreg()

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        RUN_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        if enabled:
            winreg.SetValueEx(key, APP_RUN_VALUE, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_RUN_VALUE)
            except FileNotFoundError:
                pass
