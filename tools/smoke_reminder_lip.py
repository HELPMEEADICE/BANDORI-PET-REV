"""Play a short quiet PCM test tone on the default device, with Qt and the GIL blocked.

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
import uuid

from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bandori_audio.tts_manager import TTSPlayer
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE, SAMPLE_RATE
from bandori_core import _pet_audio, _pet_ipc, ipc_bus
from bandori_core.mapped_memory import queue_file_path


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
    os.environ["BANDORI_PET_IPC_SERVER_NAME"] = "audio-probe-" + uuid.uuid4().hex
    paths = [queue_file_path(key()) for key in (
        ipc_bus.ipc_inbound_queue_key, ipc_bus.ipc_reliable_inbound_queue_key,
        ipc_bus.ipc_broadcast_queue_key, ipc_bus.ipc_control_queue_key,
    )]
    app = QCoreApplication([])
    player = TTSPlayer(app)
    errors, callbacks = [], []
    player.error.connect(errors.append)
    player.mouth_pose_changed.connect(lambda *args: callbacks.append(args))
    pcm = b"".join(struct.pack("<h", round(240 * math.sin(2 * math.pi * 220 * i / SAMPLE_RATE)))
                   for i in range(SAMPLE_RATE // 3))
    router = _pet_ipc.NativeRouter(paths, "main-audio-probe", [], slots=[32, 8, 64, 8])

    def play(character):
        player.enqueue(pcm, QWEN_PCM_MEDIA_TYPE, ("bo", "English", False), character=character)
        assert not errors, errors
        assert not player._level_timer.isActive()

    try:
        play("香澄")
        player.finish_input()
        hold_gil(850)
        assert player.is_idle() and player._playback.layout() is None
        assert router.stats()["forwarded"] >= 3
        play("香澄")
        hold_gil(140)
        play("兰")
        hold_gil(140)
        player.stop()
        router.sync()
        stats = router.stats()
        assert not callbacks and not router.drain() and not stats["events"]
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
        player.stop()
        router.close()
    assert not any(path.exists() for path in paths)


if __name__ == "__main__":
    main()
