from pathlib import Path

from bandori_core.app_info import APP_NAME
from bandori_core.process_utils import app_runtime_dir, ipc_server_name


def chat_lock_path() -> Path:
    runtime_dir = app_runtime_dir()
    server_name = ipc_server_name() or APP_NAME
    safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in server_name)
    return runtime_dir / f"{safe_name}-chat.lock"


def chat_window_is_active() -> bool:
    lock = chat_lock_path()
    return _is_locked(lock) or _is_locked(lock.with_suffix(".compact.lock"))


def _is_locked(path: Path) -> bool:
    # A compact-only Rust process can still have a live SQLite connection.
    # The settings importer must not overwrite that database.
    try:
        from PySide6.QtCore import QLockFile
    except Exception:
        return path.exists()

    lock = QLockFile(str(path))
    if lock.tryLock(0):
        lock.unlock()
        return False
    lock.removeStaleLockFile()
    if lock.tryLock(0):
        lock.unlock()
        return False
    return True
