"""Source compatibility entry points for the compiled BandoriPet helpers."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def program(name: str) -> Path:
    """Choose a bundled helper or a prebuilt Cargo workspace artifact."""
    binary = name + (".exe" if os.name == "nt" else "")
    installed = ROOT / binary
    if installed.is_file():
        return installed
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
