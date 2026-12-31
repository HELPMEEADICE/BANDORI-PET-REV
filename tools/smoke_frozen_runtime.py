"""Exercise the packaged Rust owner and Python settings using only private pipes.

The caller needs only the standard library. No source paths, site packages or
real configuration files are passed to either component.
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid


def environment(root, folder):
    home = folder / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("BANDORI", "CARGO", "PYTHON", "VIRTUAL_ENV", "QT_", "QML", "PYO3", "RUSTUP")
    )}
    if os.name == "nt":
        system = Path(os.environ["SystemRoot"])
        env["PATH"] = os.pathsep.join(map(str, (system / "System32", system)))
    else:
        env["PATH"] = os.defpath
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "TEMP", "TMP", "TMPDIR", "BANDORI_PET_PLUGIN_HOME"):
        env[key] = str(home)
    env.update(
        BANDORI_PET_IPC_SERVER_NAME="package-" + uuid.uuid4().hex,
        BANDORI_PLUGIN_SAFE_MODE="1", BANDORI_PET_ROOT=str(root), BANDORI_PET_DATA_DIR=str(folder),
        QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONUTF8="1",
        NO_PROXY="localhost,127.0.0.1,::1", HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
    )
    return env


@contextmanager
def component(program, folder, env, *args):
    frames = queue.Queue(maxsize=128)
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        [program, *args], cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as child:
        def reader():
            while line := child.stdout.readline(1024 * 1024):
                frames.put(line)
            frames.put(None)

        def receive():
            try:
                line = frames.get(timeout=45)
            except queue.Empty as exc:
                raise TimeoutError(f"{program.name} did not respond") from exc
            if not line:
                raise RuntimeError(f"{program.name} closed its pipe unexpectedly ({child.poll()})")
            return line

        def send(frame, prefix=b""):
            child.stdin.write(prefix + json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")
            child.stdin.flush()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            yield child, receive, send
            code = child.wait(timeout=15)
            if code:
                raise RuntimeError(f"{program.name} exited with status {code}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            thread.join(timeout=2)
            errors.seek(0)
            diagnostics = errors.read(256 * 1024)
            if diagnostics:
                sys.stderr.buffer.write(diagnostics)
            if b"Traceback (most recent call last)" in diagnostics:
                raise RuntimeError(f"{program.name} or one of its workers logged a Python exception")
            if "--no-tray" in args and b"calendar notification was not submitted" in diagnostics:
                raise RuntimeError("A no-tray startup attempted to send a calendar notification")
            if any(b"business event rejected" in line and b"configuration busy" in line
                   for line in diagnostics.splitlines()):
                raise RuntimeError("A competing configuration write dropped a runtime event")


def settings_pipes(settings, folder, env):
    env = dict(env, BANDORI_PET_MAIN_PID=str(os.getpid()), BANDORI_RUNTIME_API="1")
    with component(settings, folder, env, "--receipt-stdin", "--peer-id", "owned-settings-smoke") as (child, read, send):
        seen = set()
        while len(seen) < 2:
            line = read()
            if not line.startswith(b"RUNTIME\t"):
                raise RuntimeError("Unexpected non-protocol output on the settings control pipe")
            frame = json.loads(line.split(b"\t", 1)[1])
            if frame["version"] != 1 or type(frame["id"]) is not int:
                raise RuntimeError("Invalid settings protocol envelope")
            method = frame["method"]
            if method == "runtime.subscribe" and "configuration.changed" in frame["params"]["topics"]:
                seen.add(method)
            elif method == "settings.command" and frame["params"] == {"command": "SCREEN_SETTINGS_QUERY", "body": "status"}:
                seen.add(method)
            else:
                raise RuntimeError("Unexpected initial settings request")
            send(dict(version=1, id=frame["id"], result={}), b"RUNTIME\t")
        # A managed settings process must notice EOF on descriptor zero and
        # leave the Qt event loop without a SHUTDOWN broadcast.
        child.stdin.close()
    print("OK settings v1 subscription, status query and parent disconnect", flush=True)


def plugin_scan(worker, folder, env):
    stage = folder / "inspection"
    stage.mkdir()
    request = folder / "request.json"
    reply = folder / "reply.json"
    (stage / "plugin.py").write_text("def invalid(:\n", encoding="utf-8")
    request.write_text(json.dumps(dict(sources=["plugin.py"], managed=True)), encoding="utf-8")
    subprocess.run([worker, "--inspect-python", stage, request, reply], cwd=folder, env=env,
                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                   capture_output=True, timeout=20, check=True)
    findings = json.loads(reply.read_text(encoding="utf-8"))
    if len(findings) != 1 or findings[0]["rule"] != "PY_SYNTAX_ERROR" or not findings[0]["blocking"]:
        raise RuntimeError("Packaged worker failed to reject an invalid managed plugin")
    print("OK on-demand Python plugin inspection", flush=True)


def owner(host, folder, env):
    result = subprocess.run([host, "--version"], cwd=folder, env=env, capture_output=True, timeout=15, check=True)
    if not result.stdout.startswith(b"BandoriPet "):
        raise RuntimeError("Installed entry point did not report its Rust application version")
    with component(host, folder, env, "--stdio", "--safe-mode", "--no-tray") as (child, receive, send):
        def call(key, method):
            send(dict(version=1, id=key, method=method, params={}))
            msg = json.loads(receive())
            if msg.get("id") != key or "result" not in msg:
                raise RuntimeError(f"Unexpected reply to {method}")
            return msg["result"]

        deadline = time.monotonic() + 45
        key = 0
        while time.monotonic() < deadline:
            key += 1
            status = call(key, "runtime.status")
            if status["pid"] != child.pid or not status["wizard"] or status["pets"]:
                raise RuntimeError("Empty data directory did not select the first-run wizard")
            if any(c["kind"] == "settings" and c["ready"] and not c["retired"] for c in status["children"]):
                break
            time.sleep(0.1)
        else:
            raise TimeoutError("The frozen first-run wizard did not register with its Rust parent")
        call(key + 1, "runtime.shutdown")
    print("OK", result.stdout.decode().strip(), "owned startup wizard and shutdown", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="frozen build or .app/Contents/MacOS")
    args = parser.parse_args()
    root = args.directory.resolve(strict=True)
    suffix = ".exe" if sys.platform == "win32" else ""
    for test, program in ((plugin_scan, "plugin_worker"), (settings_pipes, "settings_process"), (owner, "BandoriPet")):
        with tempfile.TemporaryDirectory(prefix="Bandori 安装 probe ") as tmp:
            folder = Path(tmp)
            test(root / (program + suffix), folder, environment(root, folder))


if __name__ == "__main__":
    main()
