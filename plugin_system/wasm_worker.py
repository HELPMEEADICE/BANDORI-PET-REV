"""Locate and invoke standalone Rust workers for offline package validation."""

import os
import subprocess
import sys
from pathlib import Path

from bandori_core.process_utils import app_base_dir, hidden_subprocess_kwargs

from .models import PluginError


def worker_path(language: str = "wasm") -> Path:
    if language not in ("wasm", "lua"):
        raise PluginError("Expected a WASM or Lua plugin worker")
    name = f"bandori-{language}-worker" + (".exe" if sys.platform == "win32" else "")
    base = app_base_dir()
    candidates = [base / name]
    if not getattr(sys, "frozen", False):
        target = base / (os.environ.get("CARGO_TARGET_DIR") or "native/pet_backend/target")
        candidates.extend(target / profile / name for profile in ("release", "debug"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise PluginError(
        f"Missing Rust {language.upper()} plugin worker. Reinstall BandoriPet or run "
        f"cargo build --manifest-path native/pet_backend/Cargo.toml -p bandori-{language}-worker --locked"
    )


def validate_entrypoint(root: Path, entrypoint: str, *, language: str = "wasm") -> None:
    try:
        result = subprocess.run(
            [worker_path(language), "--validate", root, entrypoint],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=10, **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PluginError(f"Could not validate {language.upper()} plugin: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[:2048]
        raise PluginError(detail or f"{language.upper()} validator exited with code {result.returncode}")
