"""Measure a real native pet with temporary settings and four private IPC lanes.

Pass one or two --program paths. Each run starts hidden, captures a current
frame while hidden, then shows the same pet and verifies a clean IPC shutdown.
CPU time is expressed as a percentage of one logical core. RSS includes GPU
driver allocations in the process, not dedicated video memory.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import psutil
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bandori_core.mapped_memory import queue_file_path
from bandori_core.shared_memory_ipc import (
    SharedMemoryLineQueue,
    decode_ipc_envelope,
    encode_ipc_envelope,
)


def sample(process, seconds):
    time.sleep(0.5)
    start_rss = process.memory_info().rss
    process.cpu_percent()
    time.sleep(seconds)
    cpu = process.cpu_percent()
    end_rss = process.memory_info().rss
    return {"cpu_pct": cpu, "rss_bytes": end_rss, "rss_delta_bytes": end_rss - start_rss}


def measure(program, model, seconds):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="pet-render-")))
        config = root / "config.json"
        config.write_text(json.dumps({
            "models": [{"character": "kasumi", "costume": "benchmark", "path": str(model)}],
            "fps": 60, "hide_live2d_model": True, "drag_locked": True,
        }), encoding="utf-8")
        args = [program, "--model-path", model, "--character", "kasumi", "--costume", "benchmark",
                "--config", config, "--root", root, "--assets-root", ROOT,
                "--parent-pid", str(os.getpid()), "--exit-after", str(2 * seconds + 60)]
        queues = {}
        for lane in ("inbound", "reliable-inbound", "broadcast", "control"):
            queue = SharedMemoryLineQueue.create("render-" + uuid.uuid4().hex, slot_count=64)
            stack.callback(queue.close)
            args.extend(["--" + lane, str(queue_file_path(queue.key))])
            queues[lane] = queue

        def send(line):
            if not queues["control"].publish(encode_ipc_envelope("benchmark", line, reliable=True)):
                raise RuntimeError("Could not publish control message")

        def wait_for(name):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and child.poll() is None:
                for raw in queues["reliable-inbound"].read_available():
                    event, _, payload = decode_ipc_envelope(raw).line.partition("\t")
                    if event != "NATIVE_EVENT":
                        continue
                    message = json.loads(payload)
                    if message["event"] == "error":
                        raise RuntimeError(message["data"])
                    if message["event"] == name:
                        if name != "presentation" or message["data"]["visible"]:
                            return
                time.sleep(0.005)
            raise RuntimeError(f"Missing {name} event, child exit {child.poll()}")

        env = os.environ.copy()
        env.pop("BANDORI_PET_SNAPSHOT", None)
        start = time.monotonic()
        with subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL) as child:
            try:
                wait_for("ready")
                ready_ms = (time.monotonic() - start) * 1000
                process = psutil.Process(child.pid)
                hidden = sample(process, seconds)
                path = root / "frame.png"
                send("NATIVE_CONTROL\t" + json.dumps({
                    "character": "kasumi", "command": "snapshot", "path": str(path),
                }))
                wait_for("snapshot")
                with Image.open(path) as image:
                    if image.getchannel("A").getbbox() is None:
                        raise RuntimeError("Empty hidden frame")
                send('SETTINGS\t{"hide_live2d_model":false}')
                wait_for("presentation")
                visible = sample(process, seconds)
                send("SHUTDOWN")
                if child.wait(timeout=5):
                    raise RuntimeError(f"Exit {child.returncode}")
                return {"program": str(program), "model": str(model), "seconds": seconds,
                        "ready_ms": ready_ms, "hidden": hidden, "visible": visible}
            finally:
                if child.poll() is None:
                    child.kill()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", required=True, action="append", type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--seconds", type=int, default=5)
    options = parser.parse_args()
    if min(options.seconds, options.rounds) < 1:
        parser.error("seconds and rounds must be positive")
    for index in range(options.rounds):
        programs = options.program if index % 2 == 0 else reversed(options.program)
        for executable in programs:
            print(json.dumps(measure(executable.resolve(), options.model.resolve(), options.seconds)),
                  flush=True)
