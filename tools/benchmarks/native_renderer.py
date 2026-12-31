"""Compare two Release renderers using paired cold and warm model caches.

Only the unpacked model cache is reset. The OS file and driver caches are not
flushed. The launcher and IPC observer are outside the measured process tree.
"""
import argparse
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import time

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smoke_native_interaction import ROOT, model_spec, renderer  # noqa: E402


def sample(args, spec, session, binary):
    with renderer(spec, args.character, False, False, session=session, binary=binary) as (probe, directory):
        probe.start_frame(False)
        process = psutil.Process(probe.child.pid)
        assert not process.children(recursive=True), "unexpected child in isolated renderer"
        start = time.perf_counter()
        process.cpu_percent(None)
        while time.perf_counter() - start < args.idle_seconds:
            probe.poll()
            time.sleep(.015)
        cpu = process.cpu_percent(None)
        memory = process.memory_full_info()
        result = dict(probe.milestones, rss=memory.rss, private_working_set=memory.uss,
                      cpu_one_core=cpu, threads=process.num_threads())
        if os.name == "nt":
            result["handles"] = process.num_handles()
        else:
            result["open_fds"] = process.num_fds()
        path = directory / "frame.png"
        mark = time.perf_counter()
        probe.control("snapshot", path=str(path))
        probe.receive("snapshot", path=str(path))
        result["snapshot_ms"] = round((time.perf_counter() - mark) * 1000, 3)
        from PIL import Image
        with Image.open(path) as image:
            assert image.getchannel("A").getbbox(), "empty hardware-rendered frame"
        path.unlink()
        probe.shutdown()
        return result


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--model", default="models/arisa.zst::live_default/model.json")
    parser.add_argument("--character", default="arisa")
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--idle-seconds", type=float, default=1.5)
    args = parser.parse_args()
    if args.pairs < 1 or not (1 <= args.idle_seconds <= 20):
        parser.error("require at least one pair and a 1 to 20 second idle sample")
    spec = model_spec(ROOT, args.model)
    programs = {k: getattr(args, k).resolve(strict=True) for k in ("before", "after")}
    rows = []
    for pair in range(args.pairs):
        order = list(programs)
        if pair % 2:
            order.reverse()
        for label in order:
            session = tempfile.TemporaryDirectory(prefix="renderer-pair-")
            with session:
                for cache in ("cold", "warm"):
                    row = sample(args, spec, session, programs[label])
                    rows.append(dict(pair=pair, binary=label, cache=cache, sample=row))
                    print(json.dumps(rows[-1]), flush=True)
    for label, program in programs.items():
        for cache in ("cold", "warm"):
            group = [r["sample"] for r in rows if r["binary"] == label and r["cache"] == cache]
            stats = {k: median(r[k] for r in group) for k in group[0]}
            print(json.dumps(dict(binary=label, cache=cache, bytes=program.stat().st_size, median=stats)))


if __name__ == "__main__":
    main()
