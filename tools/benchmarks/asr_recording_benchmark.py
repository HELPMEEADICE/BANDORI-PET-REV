"""Compare historical Qt recording workers on identical synthetic PortAudio input.

Measurements cover memory usage and stop-to-WAV latency.
Build the release audio extension first. Requires Git history, a C compiler
(CC or cc) and the normal Python runtime dependencies.
"""

import argparse
import ctypes as C
import json
import math
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from zlib import crc32


ROOT = Path(__file__).resolve().parents[2]
PYTHON_QT_REVISION = "498d22aa1e7d04546f8328fc7a84f045029c4f1d"
RUST_QT_REVISION = "d9d70472675ccbcb82b37109a9d781d33e7657f8"
SAMPLE_RATE = 16_000
MIB = 1024 * 1024
CALLBACK = C.CFUNCTYPE(C.c_int, C.POINTER(C.c_float), C.c_void_p, C.c_ulong,
                        C.c_void_p, C.c_ulong, C.c_void_p)


def peak_rss(process):
    if sys.platform == "win32":
        return process.memory_info().peak_wset
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def child(mode, fixture_path, worker_path, seconds, repetitions):
    # Warm both processes with the same libraries before recording. Report
    # the recording's memory cost independently of import-time savings.
    import numpy as np
    import psutil
    import sounddevice
    import soundfile  # noqa: F401
    from PySide6.QtCore import QCoreApplication, Qt
    from bandori_core import _pet_audio  # noqa: F401

    app = QCoreApplication([])
    fixture = C.CDLL(fixture_path)
    fixture.fixture_configure.argtypes = [C.c_ulong]
    fixture.Pa_OpenDefaultStream.argtypes = [
        C.POINTER(C.c_void_p), C.c_int, C.c_int, C.c_ulong, C.c_double,
        C.c_ulong, CALLBACK, C.c_void_p,
    ]
    fixture.Pa_StartStream.argtypes = [C.c_void_p]
    fixture.Pa_CloseStream.argtypes = [C.c_void_p]

    class LegacyInputStream:
        def __init__(self, *, samplerate, channels, dtype, callback):
            assert dtype == "float32"
            self.stream = C.c_void_p()

            @CALLBACK
            def feed(samples, _out, frames, _time, _flags, _user):
                block = np.ctypeslib.as_array(samples, shape=(frames,)).reshape(frames, 1)
                callback(block, frames, None, None)
                return 0

            self.feed = feed
            assert fixture.Pa_OpenDefaultStream(C.byref(self.stream), channels, 0, 1,
                                                samplerate, 0, self.feed, None) == 0

        def __enter__(self):
            assert fixture.Pa_StartStream(self.stream) == 0
            return self

        def __exit__(self, *_exc):
            assert fixture.Pa_CloseStream(self.stream) == 0

    worker_class = runpy.run_path(worker_path)["ASRRecorderWorker"]
    if mode == "python":
        worker_class.run.__globals__["_SOUNDDEVICE_MODULE"] = SimpleNamespace(InputStream=LegacyInputStream)
    else:
        sounddevice._libname = fixture_path

    process = psutil.Process()
    initial_rss = process.memory_info().rss
    frames = seconds * SAMPLE_RATE
    timings = []
    checksum = None
    for index in range(repetitions + 1):
        fixture.fixture_configure(frames)
        worker = worker_class({"asr_sample_rate": SAMPLE_RATE, "asr_max_record_seconds": 300})
        output = []
        errors = []
        worker.audio_ready.connect(lambda audio, kind: output.append((time.perf_counter_ns(), audio, kind)),
                                   Qt.ConnectionType.DirectConnection)
        worker.error.connect(errors.append, Qt.ConnectionType.DirectConnection)
        worker.start()
        deadline = time.monotonic() + 15
        while not fixture.fixture_ready() and worker.isRunning() and time.monotonic() < deadline:
            time.sleep(0.001)
        ready = fixture.fixture_ready()
        # Vary stop phase relative to the legacy 40 ms polling loop.
        time.sleep((index * 7 % 40) / 1000)
        stop = time.perf_counter_ns()
        worker.requestInterruption()
        if not worker.wait(15_000) or not ready or len(output) != 1:
            raise RuntimeError(f"{mode} recording failed: {errors}")
        stamp, wav, kind = output.pop()
        assert len(wav) == frames * 2 + 44 and kind == "audio/wav"
        digest = crc32(wav)
        if checksum is None:
            checksum = digest
        assert digest == checksum
        if index:
            timings.append((stamp - stop) / 1_000_000)
        del wav, worker
        app.processEvents()
    peak = peak_rss(process)
    print(json.dumps({
        "mode": mode, "seconds": seconds, "runs": repetitions,
        "peak_rss_mib": round(peak / MIB, 2),
        "rise_over_initial_rss_mib": round((peak - initial_rss) / MIB, 2),
        "stop_p50_ms": round(statistics.median(timings), 3),
        "stop_p95_ms": round(sorted(timings)[math.ceil(0.95 * len(timings)) - 1], 3),
        "wav_crc32": checksum,
    }))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=PYTHON_QT_REVISION, help="Trusted Python Qt recorder revision")
    parser.add_argument("--seconds", type=int, nargs="+", default=[60, 180])
    parser.add_argument("--repetitions", type=int, default=30)
    options = parser.parse_args()
    if options.repetitions < 1 or any(not 1 <= value < 300 for value in options.seconds):
        parser.error("Use positive repetitions and clips from 1 to 299 seconds")
    with tempfile.TemporaryDirectory(prefix="bandori-asr-bench-") as temp:
        directory = Path(temp)
        # The production settings window no longer records or assembles WAVs.
        # Run both Qt adapters from history without importing the current ASR.
        workers = {}
        for mode, revision in (("python", options.baseline), ("rust", RUST_QT_REVISION)):
            source = subprocess.run(
                ["git", "show", f"{revision}:bandori_audio/asr_manager.py"],
                cwd=ROOT, capture_output=True,
            )
            if source.returncode:
                parser.error(f"Cannot read Qt recorder at {revision}. Check local Git history.")
            workers[mode] = directory / f"{mode}_asr.py"
            workers[mode].write_bytes(source.stdout)
        filename = {"win32": "fixture.dll", "darwin": "fixture.dylib"}.get(sys.platform, "fixture.so")
        fixture = directory / filename
        flags = ["-dynamiclib"] if sys.platform == "darwin" else ["-shared"]
        if sys.platform != "win32":
            flags.append("-fPIC")
        subprocess.run([os.environ.get("CC", "gcc" if sys.platform == "win32" else "cc"),
                        *flags, "-O2", "-std=c11", "-o", str(fixture),
                        str(Path(__file__).with_name("asr_portaudio_fixture.c"))], check=True)
        for seconds in options.seconds:
            reports = []
            for mode, worker in workers.items():
                reports.append(json.loads(subprocess.check_output([
                    sys.executable, __file__, "--child", mode, str(fixture), str(worker),
                    str(seconds), str(options.repetitions),
                ], cwd=ROOT, text=True)))
            assert reports[0]["wav_crc32"] == reports[1]["wav_crc32"]
            print(json.dumps(reports), flush=True)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        _, _, mode, fixture_path, worker_path, seconds, repeats = sys.argv
        child(mode, fixture_path, worker_path, int(seconds), int(repeats))
    else:
        main()
