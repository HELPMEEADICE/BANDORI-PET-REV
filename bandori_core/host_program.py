"""Resolve the native owner without importing any UI or building at runtime."""
import os
from pathlib import Path
import sys


def host_program(root) -> Path:
    name = "BandoriPet.exe" if sys.platform == "win32" else "BandoriPet"
    packaged = Path(root) / name
    if getattr(sys, "frozen", False):
        return packaged
    override = os.environ.get("BANDORI_HOST")
    if override:
        return Path(override).absolute()
    target = Path(os.environ.get("CARGO_TARGET_DIR") or Path(root) / "native" / "pet_backend" / "target")
    for path in (packaged, target / "release" / name, target / "debug" / name):
        if path.is_file():
            return path.absolute()
    # Resolving commands for a shortcut or a staged build can precede linking.
    return target / "release" / name
