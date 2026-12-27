"""Synthetic RGB screen pipeline comparison. Never accesses a display."""
import argparse
import base64
import io
import json
import math
import statistics
import subprocess
import sys
import time

import psutil
from PIL import Image

SIZES = ((1920, 1080), (2560, 1440), (3840, 2160), (1080, 1920), (4480, 1440))


def fixture(w, h):
    # Mix flat panels, subpixel detail, gradients and sharp high-contrast lines.
    rows = []
    for y in range(128):
        row = bytearray()
        for x in range(512):
            if x % 128 < 2 or y < 2:
                row.extend((20, 45, 56))
            elif x < 260:
                row.extend((224, 238, 251) if y % 16 < 6 or x % 7 < 2 else (40, 32, 60))
            else:
                row.extend((x % 256, y * 2, (x * 3 + y * 5) % 256))
        rows.append((row * (1 + w // 512))[:w * 3])
    return b"".join(rows[i % 128] for i in range(h))


def legacy(rgb, w, h):
    start = time.perf_counter_ns()
    image = Image.frombytes("RGB", (w, h), rgb)
    captured = time.perf_counter_ns()
    scale = 1280 / max(w, h)
    if scale < 1:
        image = image.resize((max(1, int(w * scale)), max(1, int(h * scale))))
    resized = time.perf_counter_ns()
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    encoded = time.perf_counter_ns()
    url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    end = time.perf_counter_ns()
    return image.size, len(url), (captured - start, resized - captured, encoded - resized, end - encoded)


def stats(values):
    return [round(stat(values) / 1e6, 3) for stat in (
        statistics.median, lambda xs: sorted(xs)[math.ceil(0.95 * len(xs)) - 1])]


def measure(run, w, h, n):
    rgb = fixture(w, h)
    process = psutil.Process()
    before = process.memory_info().rss
    for _ in range(3):
        run(rgb, w, h)
    warm = process.memory_info().rss
    times = []
    for _ in range(n):
        start = time.perf_counter_ns()
        size, length, parts = run(rgb, w, h)
        times.append((*parts, time.perf_counter_ns() - start))
    memory = process.memory_info()
    return dict(source=[w, h], output=size, chars=length, samples=n,
                ms=dict(zip(("input", "resize", "png", "url", "total"), map(stats, zip(*times)))),
                rss_before=before, peak_rss=getattr(memory, "peak_wset", None), rss_drift=memory.rss - warm)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--size", type=int, choices=range(len(SIZES)))
    args = parser.parse_args()
    if args.size is None:
        for i in range(len(SIZES)):
            subprocess.run([sys.executable, __file__, "--samples", str(args.samples), "--size", str(i)], check=True)
    else:
        print(json.dumps(measure(legacy, *SIZES[args.size], args.samples)))
