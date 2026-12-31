"""Compatibility command for checkout users. The Rust executable owns the app."""
import os
from pathlib import Path
import subprocess
import sys

from bandori_core.host_program import host_program


def main():
    root = Path(__file__).resolve().parent
    program = host_program(root)
    if not program.is_file():
        raise SystemExit(
            "BandoriPet has not been built. Run cargo build --locked --release "
            "--manifest-path native/pet_backend/Cargo.toml -p bandori-host "
            "-p bandori-pet-native -p pet-assets"
        )
    os.environ.setdefault("BANDORI_PYTHON", sys.executable)
    args = [str(program), "--root", str(root), *sys.argv[1:]]
    if os.name == "nt":
        # The Windows CRT joins argv with spaces without applying quoting.
        args = [subprocess.list2cmdline([arg]) for arg in args]
    os.execv(str(program), args)


if __name__ == "__main__":
    main()
