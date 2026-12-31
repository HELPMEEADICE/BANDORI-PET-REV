"""Run a real native window/GPU smoke test with an isolated configuration.

python tools/smoke_native_backend.py --model models/kasumi.zst::live_default/model.json
Use --pixel to exercise the native sprite renderer. No user config is written.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

from _renderer_probe import model_spec

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bandori_core.mapped_memory import queue_file_path  # noqa: E402
from bandori_core.native_pet import native_program_and_args  # noqa: E402
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, decode_ipc_envelope, encode_ipc_envelope  # noqa: E402


def check_wayland_placement(queues, character):
    """Exercise the compositor round trip through the production control queues."""
    target = None
    sent = 0
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        for raw in queues[0].read_available():
            command, _, payload = decode_ipc_envelope(raw).line.partition("\t")
            if command != "PEER_POS":
                continue
            position = json.loads(payload)
            scale = position.get("wayland_scale")
            if not scale:
                continue
            x, y = position["x"], position["y"]
            if target is None:
                target = (x - 24 if x > 24 else x + 24, y)
                request = {"character": character, "command": "position",
                           "x": target[0], "y": target[1]}
                queues[3].publish(encode_ipc_envelope(
                    "smoke", "NATIVE_CONTROL\t" + json.dumps(request), reliable=True))
                sent = time.monotonic()
            elif time.monotonic() - sent > 0.5 and max(abs(x - target[0]), abs(y - target[1])) <= scale:
                print(f"Wayland compositor returned ({x}, {y}) at {scale}×")
                return
        time.sleep(0.03)
    raise RuntimeError("No confirmed Wayland companion placement after requesting a move")


def check_pixel_switch(queues, model):
    """Exercise mode changes over the same control lane as the radial menu."""
    positions = []
    events = []

    def poll():
        for queue in queues[:2]:
            for raw in queue.read_available():
                command, _, payload = decode_ipc_envelope(raw).line.partition("\t")
                if command == "PEER_POS":
                    p = json.loads(payload)
                    positions.append(tuple(p[k] for k in ("x", "y", "w", "h")))
                elif command == "NATIVE_EVENT":
                    event = json.loads(payload)
                    if event["event"] == "error":
                        raise RuntimeError(event)
                    events.append((event["event"], event["data"]))

    def wait_for(predicate):
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            poll()
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError((positions, events))

    def settings(**patch):
        assert queues[3].publish(encode_ipc_envelope(
            "smoke", "SETTINGS\t" + json.dumps(patch), reliable=True))

    poll()
    assert len(set(positions)) == 1, positions
    initial = positions[-1]
    assert initial[:2] == (model["pixel_window_x"], model["pixel_window_y"]), initial
    for old, new in (("pixel", "live2d"), ("live2d", "pixel")):
        positions.clear()
        events.clear()
        settings(models=[dict(model, pet_mode=new)], live2d_quality="ultra")
        wait_for(lambda: ("mode", {"pet_mode": new}) in events and positions)
        assert any(k == "placement" and d["pet_mode"] == old for k, d in events)
        if new == "live2d":
            assert positions[-1][:2] == (model["window_x"], model["window_y"]), positions
            assert positions[-1][2:] != initial[2:]
        else:
            assert positions[-1] == initial, positions
    settings(drag_locked=False)
    wait_for(lambda: positions[-1] != initial)
    print("Pixel lock, placement, Live2D round trip and wandering passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--character", default="kasumi")
    parser.add_argument("--costume", default="smoke-test")
    parser.add_argument("--pixel", action="store_true")
    parser.add_argument("--pixel-roundtrip", action="store_true",
                        help="Start locked in pixel mode, switch to a real costume and back, then wander")
    parser.add_argument("--assets-root", type=Path, default=ROOT, help="Optional frozen build directory")
    parser.add_argument("--wayland-companion", action="store_true",
                        help="Verify native display and a KDE/GNOME compositor move with DISPLAY unset")
    parser.add_argument("--show-fps", action="store_true")
    parser.add_argument("--output", default=str(ROOT / ".runtime" / "neocari-smoke.png"))
    args = parser.parse_args()
    args.model = model_spec(ROOT, args.model)
    if args.pixel_roundtrip:
        args.pixel = True
    Path(args.output).resolve().parent.mkdir(parents=True, exist_ok=True)
    queues = [SharedMemoryLineQueue.create("native-smoke-" + uuid.uuid4().hex, slot_count=32) for _ in range(4)]
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="bandori-native-smoke-") as directory:
            config = Path(directory) / "config.json"
            model = {"character": args.character, "costume": args.costume, "path": args.model, "pet_mode": "pixel" if args.pixel else "live2d"}
            if not args.wayland_companion:
                model.update(pixel_window_x=90, pixel_window_y=110, window_x=200, window_y=100)
            config.write_text(json.dumps({"models": [model], "fps": 60, "show_fps": args.show_fps, "live2d_scale": 70, "drag_locked": args.pixel_roundtrip or args.wayland_companion}), encoding="utf-8")
            program, arguments = native_program_and_args(
                args.assets_root.resolve(), args.character, args.costume, args.model,
                config_path=config, data_dir=directory,
            )
            for flag, queue in zip(["--inbound", "--reliable-inbound", "--broadcast", "--control"], queues):
                arguments[arguments.index(flag) + 1] = str(queue_file_path(queue.key))
            env = os.environ.copy()
            if args.wayland_companion:
                env.pop("DISPLAY", None)
            env["BANDORI_PET_SNAPSHOT"] = str(Path(args.output).resolve())
            arguments.extend(["--exit-after", "30"])
            process = subprocess.Popen([program, *arguments], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            started = time.monotonic()
            ready = None
            captured = False
            requested = False
            frame_path = str(Path(args.output).with_suffix(".frame.png").resolve())
            while time.monotonic() - started < 25:
                for line in queues[1].read_available():
                    envelope = decode_ipc_envelope(line)
                    if envelope.line.startswith("NATIVE_EVENT\t"):
                        event = json.loads(envelope.line.split("\t", 1)[1])
                        if event["event"] == "error": raise RuntimeError(event["data"])
                        if event["event"] == "ready": ready = time.monotonic()
                        if event["event"] == "snapshot": captured = True
                if ready:
                    if time.monotonic() - ready > 1 and not requested:
                        queues[3].publish(encode_ipc_envelope("smoke", "NATIVE_CONTROL\t" + json.dumps({"character":args.character,"command":"snapshot","path":frame_path}), reliable=True))
                        requested = True
                    if time.monotonic() - ready > 2 and captured:
                        break
                    queues[2].publish(encode_ipc_envelope("smoke", f"LIP\t{args.character}\t0.6\t0.2"))
                if process.poll() is not None:
                    raise RuntimeError(process.communicate()[1].decode(errors="replace"))
                time.sleep(0.03)
            if ready is None: raise RuntimeError("native window did not become ready")
            if not captured: raise RuntimeError("native GPU frame capture did not complete")
            if args.pixel_roundtrip:
                check_pixel_switch(queues, model)
            if args.wayland_companion:
                check_wayland_placement(queues, args.character)
            try:
                import psutil
            except ImportError:
                pass
            else:
                libraries = [mapping.path.lower() for mapping in psutil.Process(process.pid).memory_maps()]
                assert not any("qt6" in path or "luajit" in path or "python3" in path for path in libraries), "native pet loaded a legacy runtime"
            queues[3].publish(encode_ipc_envelope("smoke", "SHUTDOWN", reliable=True))
            _, error = process.communicate(timeout=5)
            if process.returncode: raise RuntimeError(error.decode(errors="replace"))
            if args.pixel:
                lines = [decode_ipc_envelope(raw).line for raw in queues[1].read_available()]
                assert any(line.startswith("NATIVE_EVENT\t") and
                           json.loads(line.split("\t", 1)[1])["event"] == "placement" for line in lines), lines
                assert f"UNREGISTER\tPET\t{args.character}" in lines
            assert Path(args.output).is_file()
            print(f"Native GPU/window/IPC smoke passed: {args.output}")
    finally:
        if process and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        for queue in queues: queue.close()


if __name__ == "__main__":
    main()
