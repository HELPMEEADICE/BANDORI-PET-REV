"""Source compatibility entry points for the compiled BandoriPet helpers."""
import os
from pathlib import Path
import subprocess
import sys

from bandori_core.process_utils import app_base_dir

ROOT = app_base_dir().resolve()


def program(name: str) -> Path:
    """Choose a bundled helper or a prebuilt Cargo workspace artifact."""
    binary = name + (".exe" if os.name == "nt" else "")
    installed = ROOT / binary
    if installed.is_file() and not installed.is_symlink():
        return installed
    if getattr(sys, "frozen", False):
        raise FileNotFoundError(f"Missing installed component: {name}")
    target = Path(os.environ.get("CARGO_TARGET_DIR") or ROOT / "native/chat/target")
    for profile in ("release", "debug"):
        exe = target / profile / binary
        if exe.is_file():
            return exe.resolve()
    raise FileNotFoundError(
        f"{name} is missing. Build the Rust helpers with "
        "cargo build --locked --manifest-path native/chat/Cargo.toml -p pet-agent-cli"
    )


def launch(name: str) -> int:
    """Preserve stdio and status codes for scripts and legacy MCP configurations."""
    child = [str(program(name)), *sys.argv[1:]]
    env = os.environ.copy()
    env.setdefault("BANDORI_PET_ROOT", str(ROOT))
    if os.name != "nt":
        os.execve(child[0], child, env)
    return subprocess.call(child, env=env)
