"""Exercise the built Rust router and a real cx_Freeze AI event helper.

Pass the build directory (or a macOS app's Contents/MacOS directory). No UI,
settings or network are needed. build_ipc.py also checks the source extension
before freezing, as a queue-only build has the same BACKEND identifier.
"""
import argparse
from contextlib import closing
from importlib.machinery import EXTENSION_SUFFIXES
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


def _check_helper(helper, router, out, decode):
    event = {"source": "ipc-smoke", "state": "done", "text": "中文・日本語🐈"}
    router.subscribe(["AI_EVENT"])
    result = subprocess.run([str(helper), "--raw-json", json.dumps(event, ensure_ascii=False)],
                            cwd=helper.parent, capture_output=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode:
        raise RuntimeError(f"Frozen helper failed: {result.stderr.decode(errors='replace')}")
    router.sync()
    events = router.drain()
    if len(events) != 1:
        raise RuntimeError(f"Expected one frozen AI event, got {events!r}")
    sender, line = events[0]
    topic, _, payload = line.partition("\t")
    if not sender.startswith("oneshot-") or topic != "AI_EVENT" or json.loads(payload) != event:
        raise RuntimeError(f"Unexpected frozen AI event: {events!r}")
    if [decode(raw)[1] for raw in out.read_available()] != [line]:
        raise RuntimeError("Frozen AI event did not reach the native broadcast queue exactly once")


def _check(path, *, extension=False):
    # Run using only the standard library and this exact package directory.
    root = path.parent.parent if extension else path / "lib"
    if not extension and sys.platform == "darwin" and not root.is_dir():
        root = path.parent / "Resources" / "lib"
    package = root / "bandori_core"
    candidates = [package / ("_pet_ipc" + s) for s in EXTENSION_SUFFIXES]
    found = [p.resolve() for p in candidates if p.is_file()]
    if len(found) != 1 or (extension and found[0] != path):
        raise RuntimeError(f"Expected one _pet_ipc extension at {path}, found {found}")
    if extension:
        source = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(source))
        import bandori_core
        bandori_core.__path__ = [str(package), str(source / "bandori_core")]
    else:
        sys.path.insert(0, str(root))
    from bandori_core import _pet_ipc as native
    loaded = Path(native.__file__).resolve()
    if native.BACKEND != "rust-pet-ipc" or loaded != found[0]:
        raise RuntimeError(f"Unexpected Rust IPC extension: {loaded}, expected {path}")

    from bandori_core.ipc_bus import main_queue_paths
    paths = main_queue_paths()
    lip = "LIP\t愛音\t0.5\t0"
    command = 'NATIVE_CONTROL\t{"character":"愛音","command":"status"}'
    with (closing(native.NativeRouter(paths, "probe-owner", [])) as router,
          closing(native.NativeSender(paths[:2], "probe-sender")) as sender,
          closing(native.NativeQueue.attach(paths[2])) as out,
          closing(native.NativeQueue.attach(paths[3])) as control):
        if not sender.send([lip, command]):
            raise RuntimeError("Native sender rejected the IPC probe")
        router.sync_settings()
        router.sync()
        for queue, line, reliable in ((out, lip, False), (control, command, True)):
            frames = [native.decode_envelope(raw) for raw in queue.read_available()]
            if frames != [("probe-owner", line, "", "", reliable)]:
                raise RuntimeError(f"Unexpected routed frame: {frames!r}")
        if router.drain() or router.stats()["events"]:
            raise RuntimeError("Unsubscribed native traffic leaked into the business mailbox")
        if not extension:
            helper = path / ("bandori-ai-event.exe" if os.name == "nt" else "bandori-ai-event")
            _check_helper(helper, router, out, native.decode_envelope)
    if any(p.exists() for p in paths):
        raise RuntimeError(f"IPC queues still present after shutdown: {paths}")
    print(f"Rust IPC probe passed ({'extension' if extension else 'frozen helper'}): {loaded}")


def smoke(directory, *, extension=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BANDORI_", "PYTHON"))}
    with tempfile.TemporaryDirectory(prefix="bandori-frozen-ipc-") as tmp:
        env.update(BANDORI_PET_IPC_SERVER_NAME="ipc-smoke-" + uuid.uuid4().hex,
                   TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTHONNOUSERSITE="1")
        args = ["--extension"] if extension else []
        subprocess.run([sys.executable, "-ISB", str(Path(__file__).resolve()), "--isolated", *args,
                        str(Path(directory).resolve(strict=True))], cwd=tmp, env=env, timeout=30, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--extension", action="store_true", help="Check the source extension before freezing")
    parser.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    (_check if args.isolated else smoke)(args.path, extension=args.extension)
