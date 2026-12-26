"""Check standalone menu startup. Pass --show to exercise a real popup cycle."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import threading
import time


def exercise_popup(process):
    session = dict(version=1, character_id="smoke", request_id=1)
    items = [dict(action="chat", label="Chat", glyph="💬", color=[82, 120, 196])]
    show = dict(session, coordinate_space="output_center", items=items)
    for command, data, expected in (("SHOW", show, "OPEN"), ("CLOSE", session, "CLOSED")):
        process.stdin.write(f"{command}\t{json.dumps(data)}\n".encode())
        process.stdin.flush()
        for line in process.stdout:
            if line.startswith(b"STATE\t") and json.loads(line[6:]) == dict(session, state=expected):
                break
        else:
            raise RuntimeError(f"Missing {expected} from menu: {process.stderr.read()!r}")
        if expected == "OPEN":
            # OPEN precedes the first frame. Keep the surface alive through expansion.
            time.sleep(0.35)


def smoke(directory, *, show=False):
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
            if show and line == b"READY":
                exercise_popup(process)
            _, errors = process.communicate(b"EXIT\n")
        finally:
            watchdog.cancel()
    if process.returncode or line != b"READY":
        raise RuntimeError(f"Frozen menu failed ({process.returncode}): {line!r} {errors!r}")
    print(f"Frozen Rust radial menu smoke passed: {binary}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    smoke(args.directory, show=args.show)
