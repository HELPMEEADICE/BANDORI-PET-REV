"""Paired Windows desktop observations for the pinned Qt owner and Rust owner.

Build the release programs and adapters in both trusted checkouts. Supply the
unmodified 1dbf09b tree via --baseline. Both sides use the same release
renderer, input assets, settings and child-process observer. The archived
controller and its original assertions run only in disposable installations.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from unittest.mock import patch

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smoke_native_host import Host, input_probe, prepare, ready, resources  # noqa: E402
from smoke_native_environment import PIXEL, LIVE, ROOT  # noqa: E402
from smoke_native_recovery import windows  # noqa: E402


PIN = "1dbf09b23d4ced1502d171143f753d685331dce5"
CHECKS = {
    "main.py": "cee51ad97ea7ccc0b2ef71b8104abeeab1d0c99a8ef9522c7d5b944a44cfdd2b",
    "tools/smoke_main_router.py": "e735f26deef9db9fe1e042395aed018bf29992b3f3c38cdc0a0e6c57d606c38e",
}
BACKEND = ROOT / "native/pet_backend/target/release"
CHAT = ROOT / "native/chat/target/release"
BINARIES = {
    "BANDORI_PET_NATIVE": BACKEND / "bandori-pet-native.exe",
    "BANDORI_RUST_CHAT_EXE": CHAT / "bandori-chat.exe",
    "BANDORI_RUST_RADIAL_EXE": CHAT / "bandori-radial.exe",
}
PROGRAM = BACKEND / "BandoriPet.exe"


def first_visible(process, started, stop):
    owner = psutil.Process(process.pid)
    while not stop.is_set() and process.poll() is None:
        try:
            for child in owner.children(recursive=True):
                if child.name() == "bandori-pet-native.exe" and windows(child.pid):
                    return round((time.perf_counter() - started) * 1e3, 3)
        except psutil.NoSuchProcess:
            if process.poll() is not None:
                break
        stop.wait(0.010)
    return None


@contextmanager
def visible_sample(process, started):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as observer:
        value = observer.submit(first_visible, process, started, stop)
        try:
            yield value
        finally:
            stop.set()


def steady(process, seconds):
    """Always count the interpreter launcher as well, when present."""
    owner = psutil.Process(process.pid)
    start = time.perf_counter()
    identity = None
    rows = []
    for offset in [*range(5, 5 + seconds, 10), 5 + seconds]:
        time.sleep(max(0, offset - (time.perf_counter() - start)))
        tree = [owner, *owner.children(recursive=True)]
        pets = [p for p in tree if p.name() == "bandori-pet-native.exe"]
        if len(pets) != 2 or pets[0].ppid() != pets[1].ppid():
            raise RuntimeError("Missing the two owned pets")
        pids = {p.pid for p in tree}
        if identity is not None and pids != identity:
            raise RuntimeError("Process set changed during the steady interval")
        identity = pids
        row = dict(t=time.perf_counter() - start, owner=pets[0].ppid(),
                   processes=[resources(p) for p in tree])
        if row["owner"] not in pids:
            raise RuntimeError("Incomplete process accounting")
        rows.append(row)
    return rows


def previous(driver, folder, env, seconds):
    args = [sys.executable, "-I", "-u", "-X", "utf8", str(driver), "--case", "startup"]
    if seconds:
        args.extend(("--steady-seconds", str(seconds + 10)))
    start = time.perf_counter()
    if not seconds:
        args.extend(("--started-at", str(time.monotonic_ns())))
    with subprocess.Popen(args, cwd=folder, env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8") as proc:
        try:
            if seconds:
                reached = threading.Event()
                lines = []

                def drain():
                    for line in proc.stdout:
                        lines.append(line)
                        if line.strip() == "OK targeted lip and settings":
                            reached.set()

                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                limit = time.monotonic() + 95
                while not reached.wait(0.1):
                    if proc.poll() is not None or time.monotonic() > limit:
                        raise RuntimeError("Legacy harness did not reach the paired scenario")
                result = {"samples": steady(proc, seconds)}
                proc.wait(timeout=90)
                reader.join(timeout=5)
                if reader.is_alive():
                    raise TimeoutError("Legacy process did not close stdout")
                tail = "".join(lines)
            else:
                with visible_sample(proc, start) as visible:
                    tail = proc.communicate(timeout=40)[0]
            if proc.returncode or "OK clean shutdown" not in tail:
                raise RuntimeError(f"Legacy assertions or shutdown failed ({proc.returncode}): {tail[-900:]}")
            if not seconds:
                position, = [json.loads(line[8:]) for line in tail.splitlines() if line.startswith("startup ")]
                result = dict(position_ms=position["pixel_ready_ms"], visible_ms=visible.result())
            return result
        finally:
            if proc.poll() is None:
                children = psutil.Process(proc.pid).children(recursive=True)
                for child in reversed(children):
                    if child.is_running():
                        child.kill()
                proc.kill()
                proc.wait(5)


def current(folder, env, seconds, extensions):
    host = Host(PROGRAM, folder, env, safe_mode=True)
    try:
        if seconds:
            host.wait("initial", lambda s: ready(s, PIXEL))
            host.call("config.patch", changes=dict(models=[PIXEL, LIVE], fps=47))
            state = host.wait("dual", lambda s: ready(s, PIXEL, LIVE) and len(s["children"]) == 2)
            sender = input_probe(host, state, extensions)
            del sender
            result = {"samples": steady(host.proc, seconds)}
        else:
            with visible_sample(host.proc, host.start) as visible:
                host.wait("initial", lambda s: ready(s, PIXEL), 0.010)
                position_ms = (time.perf_counter() - host.start) * 1000
            result = dict(position_ms=round(position_ms, 3), visible_ms=visible.result())
        stats = host.call("diagnostics.ipc")
        if any(stats[k] for k in ("dropped_reliable", "dropped_transient", "event_overflow",
                                  "publish_errors", "read_errors", "rejected_malformed", "rejected_route")):
            raise RuntimeError("IPC delivery failed")
        host.native()
        return result
    finally:
        host.close()


def summarize(runs):
    """Medians cover paired starts and the full set of steady samples."""
    summary = {}
    for name in ("python", "rust"):
        starts = [r for r in runs if r["owner"] == name and "position_ms" in r]
        result = {key: median(r[key] for r in starts) for key in ("position_ms", "visible_ms")}
        summary[name] = result
        for record in runs:
            if record["owner"] != name or "samples" not in record:
                continue
            samples = record["samples"]
            seconds = samples[-1]["t"] - samples[0]["t"]
            for group in ("owner", "tree"):
                metrics = {}
                for key in ("rss", "private", "threads", "handles", "cpu"):
                    values = [
                        sum(p[key] for p in row["processes"] if group == "tree" or p["pid"] == row["owner"])
                        for row in samples
                    ]
                    if key == "cpu":
                        metrics["cpu_one_core_percent"] = round(100 * (values[-1] - values[0]) / seconds, 4)
                    else:
                        metrics[key] = median(values)
                result[group] = metrics
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--renderer", type=Path, default=BINARIES["BANDORI_PET_NATIVE"])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--reverse", action="store_true", help="Invert the order within each pair")
    parser.add_argument("--steady-seconds", type=int, default=60)
    args = parser.parse_args()
    if os.name != "nt" or args.repeats < 1 or args.steady_seconds < 0:
        parser.error("Run on Windows with at least one pair and nonnegative steady time")
    baseline = args.baseline.resolve(strict=True)
    renderer = args.renderer.resolve(strict=True)
    if renderer.name != "bandori-pet-native.exe":
        parser.error("Expected a release bandori-pet-native.exe")
    for file, digest in CHECKS.items():
        if hashlib.sha256((baseline / file).read_bytes().replace(b"\r\n", b"\n")).hexdigest() != digest:
            parser.error(f"The comparison requires the original {PIN} copy of {file}")
    tag = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    extensions = ROOT / ".runtime" / "python-extensions" / tag / "bandori_core"
    if not extensions.is_dir():
        extensions = ROOT / "bandori_core"
    report = dict(system=platform.platform(), baseline=PIN, python=sys.version,
                  renderer_sha256=hashlib.sha256(renderer.read_bytes()).hexdigest(),
                  owner_sha256=hashlib.sha256(PROGRAM.read_bytes()).hexdigest(),
                  steady_seconds=args.steady_seconds, reverse=args.reverse, runs=[])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    modes = [0] * args.repeats + ([args.steady_seconds] if args.steady_seconds else [])
    for i, seconds in enumerate(modes):
        first = bool(i % 2) != args.reverse
        for native in (first, not first):
            project = ROOT if native else baseline
            assets = project / "native/pet_backend/target/release/pet_assets.dll"
            with tempfile.TemporaryDirectory(prefix="Bandori 配对 + ") as tmp:
                folder = Path(tmp)
                overrides = {**BINARIES, "BANDORI_PET_NATIVE": renderer, "BANDORI_PET_ASSETS": assets}
                with patch.dict(os.environ, {key: str(path) for key, path in overrides.items()}):
                    env = prepare(folder, extensions if native else None, project)
                if native:
                    result = current(folder, env, seconds, extensions)
                else:
                    result = previous(baseline / "tools/smoke_main_router.py", folder, env, seconds)
                if not seconds and result["visible_ms"] is None:
                    raise RuntimeError("Did not observe an owned renderer window")
                record = dict(pair=i + 1, owner="rust" if native else "python", **result)
                print(json.dumps(record), flush=True)
                report["runs"].append(record)
                args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if report["owner_sha256"] != hashlib.sha256(PROGRAM.read_bytes()).hexdigest():
        raise RuntimeError("Host changed during the benchmark")
    if report["renderer_sha256"] != hashlib.sha256(renderer.read_bytes()).hexdigest():
        raise RuntimeError("Renderer changed during the benchmark")
    report["summary"] = summarize(report["runs"])
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"]), flush=True)


if __name__ == "__main__":
    main()
