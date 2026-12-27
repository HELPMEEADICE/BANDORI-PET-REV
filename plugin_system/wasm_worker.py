"""Locate and invoke the standalone Rust worker for package validation."""

import os
import subprocess
import sys
from pathlib import Path

from bandori_core.process_utils import app_base_dir, hidden_subprocess_kwargs

from .models import PluginError


def worker_path() -> Path:
    name = "bandori-wasm-worker" + (".exe" if sys.platform == "win32" else "")
    base = app_base_dir()
    candidates = [base / name]
    if not getattr(sys, "frozen", False):
        target = base / (os.environ.get("CARGO_TARGET_DIR") or "native/pet_backend/target")
        candidates.extend(target / profile / name for profile in ("release", "debug"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise PluginError(
        "Missing Rust WASM plugin worker. Reinstall BandoriPet or run "
        "cargo build --manifest-path native/pet_backend/Cargo.toml -p bandori-wasm-worker --locked"
    )


def validate_entrypoint(root: Path, entrypoint: str) -> None:
    try:
        result = subprocess.run(
            [worker_path(), "--validate", root, entrypoint],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=10, **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PluginError(f"Could not validate WASM plugin: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[:2048]
        raise PluginError(detail or f"WASM validator exited with code {result.returncode}")
