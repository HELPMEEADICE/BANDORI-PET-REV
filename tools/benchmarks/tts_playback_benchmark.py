"""Compare the historical Qt playback ABIs on the default Windows output.

The "native" backend uses the current development binding through the original
Qt harness. This is a binding comparison, not a native host measurement.
"""

import argparse
import ast
from contextlib import suppress
import ctypes
import importlib.util
import io
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time
from uuid import UUID


ROOT = Path(__file__).resolve().parents[2]
RATE = 24_000


def guid(value):
    return (ctypes.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


class EndpointMeter:
    """Read the default rendering endpoint's peak over the last device period."""

    def __enter__(self):
        ole = ctypes.OleDLL("ole32")
        ole.CoUninitialize.restype = None
        ole.CoInitializeEx(None, 2)
        self.ole = ole
        self.objects = []
        try:
            enumerator = ctypes.c_void_p()
            ole.CoCreateInstance(
                guid("bcde0395-e52f-467c-8e3d-c4579291692e"), None, 1,
                guid("a95664d2-9614-4f35-a746-de8db63617e6"), ctypes.byref(enumerator),
            )
            self.objects.append(enumerator)
            endpoint = ctypes.c_void_p()
            self.call(enumerator, 4, (ctypes.c_int, ctypes.c_int, ctypes.c_void_p),
                      0, 1, ctypes.byref(endpoint))
            self.objects.append(endpoint)
            meter = ctypes.c_void_p()
            self.call(endpoint, 3, (ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p),
                      guid("c02216f6-8c67-4b5b-9d00-d008e73e0064"), 1, None, ctypes.byref(meter))
            self.objects.append(meter)
            self.read_peak = self.method(meter, 3, ctypes.HRESULT, ctypes.c_void_p)
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    @staticmethod
    def method(obj, slot, result, *args):
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *args)(table[slot])

    def call(self, obj, slot, args, *values):
        return self.method(obj, slot, ctypes.HRESULT, *args)(obj, *values)

    def peak(self):
        peak = ctypes.c_float()
        self.read_peak(self.objects[-1], ctypes.byref(peak))
        return peak.value

    def __exit__(self, *_exc):
        for obj in reversed(self.objects):
            self.method(obj, 2, ctypes.c_ulong)(obj)
        self.ole.CoUninitialize()


def make_packets():
    import numpy as np
    import soundfile

    tone = (0.055 * np.sin(np.arange(RATE // 5) * (2 * math.pi * 463 / RATE))).astype("float32")
    pcm = (tone[:RATE // 50] * 32768).astype("<i2").tobytes()
    packets = {"pcm_s16le": (pcm, 0.02)}
    for media_type, subtype in (("wav", "PCM_16"), ("ogg", "VORBIS")):
        buffer = io.BytesIO()
        soundfile.write(buffer, tone, RATE, format=media_type.upper(), subtype=subtype)
        packets[media_type] = (buffer.getvalue(), 0.2)
    return packets


def measure_onset(player, app, meter, audio, media_type, repetitions):
    samples = []
    for trial in range(repetitions + 1):
        player.stop()
        # Wait for the preceding endpoint period to fall silent.
        deadline = time.perf_counter() + 2
        while meter.peak() > 0.003:
            if time.perf_counter() > deadline:
                raise RuntimeError("The rendering endpoint is busy")
            time.sleep(0.001)
        start = time.perf_counter()
        player.enqueue(audio, media_type, ("hello", "English", False))
        while meter.peak() <= 0.003:
            if time.perf_counter() - start > 2:
                raise RuntimeError(f"No detectable {media_type} audio at the endpoint")
            app.processEvents()
            time.sleep(0.001)
        if trial:
            samples.append(1000 * (time.perf_counter() - start))
    return [round(statistics.median(samples), 2),
            round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1], 2)]


def measure_cpu(player, app, audio, media_type, cadence, duration):
    from PySide6.QtCore import QTimer, Qt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.QueryProcessCycleTime
    query.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong)]
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    process = kernel.GetCurrentProcess()

    def cycles():
        count = ctypes.c_ulonglong()
        if not query(process, ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        return count.value

    player.stop()
    player.enqueue(audio, media_type, ("hello", "English", False))
    player.enqueue(audio, media_type)
    feed = QTimer()
    feed.setTimerType(Qt.TimerType.PreciseTimer)
    feed.timeout.connect(lambda: player.enqueue(audio, media_type))
    limit = QTimer()
    limit.setSingleShot(True)
    limit.timeout.connect(app.quit)
    feed.start(round(cadence * 1000))
    limit.start(round(duration * 1000))
    start = time.perf_counter()
    cpu_start = time.process_time()
    cycles_start = cycles()
    app.exec()
    elapsed = time.perf_counter() - start
    percent = 100 * (time.process_time() - cpu_start) / elapsed
    million_cycles = (cycles() - cycles_start) / elapsed / 1_000_000
    feed.stop()
    return percent, million_cycles


def playback_class(revision):
    """Read only the historical playback class, without its removed AI imports."""
    from PySide6.QtCore import QObject, QTimer, Signal

    source = subprocess.check_output(
        ["git", "show", f"{revision}:bandori_audio/tts_manager.py"], cwd=ROOT)
    tree = ast.parse(source)
    tree.body = [item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.ClassDef))
                 and item.name in {"TTSPlayer", "TTSPlaybackUnavailable", "_sounddevice", "_soundfile"}]
    scope = dict(__name__="benchmark_playback", QObject=QObject, QTimer=QTimer, Signal=Signal,
                 suppress=suppress, io=io, _SOUNDDEVICE_MODULE=None, _SOUNDFILE_MODULE=None,
                 QWEN_PCM_MEDIA_TYPE="pcm_s16le", SAMPLE_RATE=RATE)
    exec(compile(tree, "benchmark_playback.py", "exec"), scope)
    return scope["TTSPlayer"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("legacy", "native"), required=True)
    parser.add_argument("--baseline", default="498d22a")
    parser.add_argument("--legacy-extension", type=Path, help="Use playback extension from the baseline checkout")
    parser.add_argument("--latency-runs", type=int, default=20)
    parser.add_argument("--cpu-seconds", type=float, default=15)
    parser.add_argument("--cpu-rounds", type=int, default=3)
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("The endpoint meter requires Windows")
    if min(options.latency_runs, options.cpu_seconds, options.cpu_rounds) <= 0:
        parser.error("Measurement durations and counts must be positive")

    from PySide6.QtCore import QCoreApplication

    if options.backend == "legacy":
        if options.legacy_extension is not None:
            spec = importlib.util.spec_from_file_location("bandori_core._pet_audio", options.legacy_extension.resolve())
            extension = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = extension
            spec.loader.exec_module(extension)
    player_class = playback_class(options.baseline if options.backend == "legacy" else "1dbf09b")
    app = QCoreApplication([])
    player = player_class()
    errors = []
    player.error.connect(errors.append)
    packets = make_packets()
    try:
        with EndpointMeter() as meter:
            latency = {kind: measure_onset(player, app, meter, packet, kind, options.latency_runs)
                       for kind, (packet, _) in packets.items()}
        player.stop()
        print(json.dumps({"backend": options.backend, "onset_ms_p50_p95": latency}), flush=True)
        for kind in ("pcm_s16le", "ogg"):
            packet, cadence = packets[kind]
            trials = [measure_cpu(player, app, packet, kind, cadence, options.cpu_seconds)
                      for _ in range(options.cpu_rounds)]
            percentages, cycles = zip(*trials)
            print(json.dumps({"backend": options.backend, "media_type": kind,
                              "cpu_one_core_pct": round(statistics.median(percentages), 3),
                              "cpu_million_cycles_per_second": round(statistics.median(cycles), 3),
                              "trials_pct": [round(value, 3) for value in percentages],
                              "trials_mcycles": [round(value, 3) for value in cycles]}), flush=True)
    finally:
        player.stop()
        if errors:
            raise RuntimeError(f"TTS playback errors: {errors}")


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    main()
