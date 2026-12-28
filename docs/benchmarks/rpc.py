"""Compare the frozen reference revision with the release plugin extension."""
from __future__ import annotations

import json
import platform
import statistics
import subprocess
import sys
import timeit
import types
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "1cf83124a5d774644735c4bedd5203a01fc59fa5"
sys.path.insert(0, str(ROOT))


def load_reference() -> types.ModuleType:
    code = subprocess.check_output(
        ["git", "show", BASELINE + ":plugin_system/protocol.py"], cwd=ROOT
    )
    module = types.ModuleType("_rpc_baseline")
    sys.modules[module.__name__] = module
    exec(compile(code, "plugin_system/protocol.py", "exec"), module.__dict__)
    return module


def measure(fn: Callable[[], Any], count: int) -> float:
    fn()
    return round(statistics.median(timeit.repeat(fn, number=count, repeat=5)) * 1e6 / count, 3)


def run(name: str) -> dict[str, Any]:
    from plugin_system import protocol
    from bandori_core import _pet_plugin

    reference = load_reference()
    module = reference if name == "python" else protocol
    assert protocol.FrameDecoder is _pet_plugin.FrameDecoder
    decoder = module.FrameDecoder()
    rows = {}
    for size in (128, 1024, 16384, 262144, 2097152):
        msg = protocol.event_message("test", "")
        msg["params"] = "a" * (size + 4 - len(reference.encode_message(msg)))
        frame = module.encode_message(msg)
        assert frame == reference.encode_message(msg) and len(frame) == size + 4
        assert decoder.feed(frame) == [msg]
        count = max(4, min(5000, (4 << 20) // size))
        batch_size = min(32, (4 << 20) // size)
        stream = frame * batch_size
        rows[size] = {
            "encode_us": measure(lambda: module.encode_message(msg), count),
            "decode_us": measure(lambda: decoder.feed(frame), count),
            "batch_size": batch_size,
            "batch_decode_us": measure(lambda: decoder.feed(stream), max(1, count // batch_size)),
        }
    rows["empty_feed_us"] = measure(lambda: decoder.feed(b""), 50000)
    if sys.platform == "win32":
        import psutil
        rows["peak_working_set_bytes"] = psutil.Process().memory_info().peak_wset
    else:
        import resource
        rows["peak_working_set_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
            1 if sys.platform == "darwin" else 1024
        )
    return rows


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(run(sys.argv[1])))
    else:
        results = {
            "baseline": BASELINE,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.processor(),
        }
        for backend in ("python", "pyo3"):
            results[backend] = json.loads(subprocess.check_output([sys.executable, __file__, backend]))
        print(json.dumps(results, indent=2))
