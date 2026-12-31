"""Locate the standalone microphone and ASR utilities used by Qt settings."""
import os
from pathlib import Path
import sys

from PySide6.QtCore import QProcessEnvironment

from bandori_audio.chat_libraries import configure_chat_audio


def executable(base_dir):
    root = Path(base_dir)
    suffix = ".exe" if sys.platform == "win32" else ""
    if getattr(sys, "frozen", False):
        packaged = root / ("chat_process" + suffix)
        if not packaged.is_file():
            raise FileNotFoundError(f"Missing packaged Rust chat executable: {packaged}. Reinstall the application.")
        return packaged.resolve()
    override = os.environ.get("BANDORI_RUST_CHAT_EXE")
    if override:
        if not Path(override).is_file():
            raise FileNotFoundError(f"Missing BANDORI_RUST_CHAT_EXE: {override}")
        return Path(override).resolve()
    name = "bandori-chat" + suffix
    # Relative CARGO_TARGET_DIR follows the caller's working directory, like Cargo.
    target = Path(os.environ.get("CARGO_TARGET_DIR") or root / "native" / "chat" / "target")
    for profile in ("release", "debug"):
        candidate = target / profile / name
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        f"Missing Rust chat executable in {target}. Run cargo build --locked "
        "--manifest-path native/chat/Cargo.toml -p bandori-chat"
    )


def child_environment():
    """Build a credential-free environment for the audio device probe."""
    env = QProcessEnvironment.systemEnvironment()
    configure_chat_audio(env)
    for key in ("BANDORI_PLUGIN_COMPONENT_TOKEN", "BANDORI_PLUGIN_RPC_TOKEN"):
        env.remove(key)
    return env
