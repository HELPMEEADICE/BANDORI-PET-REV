"""Build the standalone Slint hosts in the native/chat workspace for every release."""

from pathlib import Path

from installer.native_release import build_host


def build_chat(root: Path, *, target: str | None = None) -> Path:
    return build_host(root, "bandori-chat", target)


def build_radial(root: Path, *, target: str | None = None) -> Path:
    return build_host(root, "bandori-radial", target)
