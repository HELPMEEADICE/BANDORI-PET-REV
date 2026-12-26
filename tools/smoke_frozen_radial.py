"""Start the packaged Rust menu without a development PATH or opening a window."""
import os
from pathlib import Path
import subprocess
import sys
import threading


def smoke(directory):
    root = Path(directory).resolve()
    binary = root / ("bandori-radial.exe" if os.name == "nt" else "bandori-radial")
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONHOME", "CARGO_TARGET_DIR", "BANDORI_RUST_RADIAL_EXE"):
        env.pop(name, None)
    if os.name == "nt":
        # Do not accidentally pick up DLLs from development tools on PATH.
        windows = env["SYSTEMROOT"]
        env["PATH"] = os.pathsep.join((str(Path(windows) / "System32"), windows))
    with subprocess.Popen(
        [str(binary), "--stdio", "--parent-pid", str(os.getpid())],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        # Wait for the host's handshake before closing stdin. Sending EXIT
        # alongside EOF can race startup on an otherwise empty event loop.
        watchdog = threading.Timer(20, process.kill)
        watchdog.start()
        try:
            line = process.stdout.readline().strip()
            _, errors = process.communicate(b"EXIT\n")
        finally:
            watchdog.cancel()
    if process.returncode or line != b"READY":
        raise RuntimeError(f"Frozen menu failed ({process.returncode}): {line!r} {errors!r}")
    print(f"Frozen Rust radial menu smoke passed: {binary}")


if __name__ == "__main__":
    smoke(sys.argv[1])
