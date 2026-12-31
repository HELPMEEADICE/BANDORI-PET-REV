"""Exercise the development audio and IPC bindings with the GIL blocked.

Build tools/build_audio.py, tools/build_ipc.py and pet-ipc's ipc_peer example
before running. This probe uses temporary IPC paths and no model, DB or network.
"""

import argparse
import ctypes
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bandori_core import _pet_audio, _pet_ipc

SAMPLE_RATE = 24_000


def hold_gil(ms):
    # PyDLL retains the GIL throughout the native call. No Qt loop is run.
    if os.name == "nt":
        ctypes.PyDLL("kernel32.dll").Sleep(ms)
    else:
        ctypes.PyDLL(None).usleep(ms * 1000)


def main():
    binary = "ipc_peer.exe" if os.name == "nt" else "ipc_peer"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", type=Path, default=ROOT / "native/pet_backend/target/debug/examples" / binary)
    peer = parser.parse_args().peer.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="native-lip-") as folder:
        probe(peer, Path(folder))


def probe(peer, folder):
    paths = [folder / key for key in ("in", "reliable", "out", "control")]
    player = _pet_audio.NativeOutput()
    pcm = b"".join(struct.pack("<h", round(240 * math.sin(2 * math.pi * 220 * i / SAMPLE_RATE)))
                   for i in range(SAMPLE_RATE // 3))
    router = _pet_ipc.NativeRouter(paths, "main-audio-probe", [], slots=[32, 8, 64, 8])

    def play(character):
        player.reset()
        player.bind_lips(paths[0], "oneshot-" + uuid.uuid4().hex, character)
        assert player.enqueue(_pet_audio.prepare_playback(pcm, SAMPLE_RATE), ("bo", "English", False))

    try:
        play("香澄")
        player.finish_input()
        hold_gil(850)
        assert player.is_idle() and player.layout() is None
        assert router.stats()["forwarded"] >= 3
        play("香澄")
        hold_gil(140)
        play("兰")
        hold_gil(140)
        player.reset()
        router.sync()
        stats = router.stats()
        assert not router.drain() and not stats["events"]
        assert not stats["rejected"] and not stats["publish_errors"]
        result = subprocess.run([peer, "attach", paths[2]], input='{"op":"read"}\n',
                                encoding="utf-8", capture_output=True, check=True, timeout=5)
        ready, batch = map(json.loads, result.stdout.splitlines())
        assert ready["ready"] and not batch["dropped"]
        poses = [json.loads(raw)["line"].split("\t") for raw in batch["lines"]]
        assert len(poses) == stats["forwarded"]
        assert all(kind == "LIP" for kind, *_ in poses)
        targets = [c for _, c, *_ in poses]
        switch = targets.index("兰")
        assert targets == ["香澄"] * switch + ["兰"] * (len(poses) - switch)
        for group, resets in ((poses[:switch], 2), (poses[switch:], 1)):
            assert any(float(p[2]) > 0 for p in group)
            assert group[-1][2:] == ["0.000", "0.000"]
            assert sum(p[2:] == ["0.000", "0.000"] for p in group) >= resets
        print(json.dumps(dict(audio=_pet_audio.__file__, ipc=_pet_ipc.__file__, **stats)))
    finally:
        player.reset()
        router.close()
    assert not any(path.exists() for path in paths)


if __name__ == "__main__":
    main()
