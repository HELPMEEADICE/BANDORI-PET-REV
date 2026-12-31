"""Native parity, process boundaries and service lifecycle regressions."""
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest

from tests.native_runtime import running
from tests.test_native_pet_services import music_path


ROOT = Path(__file__).resolve().parents[1]


def native_binary(name, example=False):
    suffix = ".exe" if os.name == "nt" else ""
    path = ROOT / "native/pet_backend/target/debug"
    if example:
        path /= "examples"
    path /= name + suffix
    if not path.is_file():
        pytest.skip(f"Build native binary first: {path}")
    return path


def trace(samples):
    binary = native_binary("music_trace", True)
    data = "\n".join(f"{p} {d}" for p, d in samples) + "\nreset\n0.8 0.03\n"
    result = subprocess.run([str(binary)], input=data, text=True, capture_output=True, check=True, timeout=10)
    return [float(v) for v in result.stdout.splitlines()]


def test_strong_beats_move_more_than_barely_audible_audio():
    def lift(level):
        return -min(trace([(level if frame < 5 else 0, 1 / 60) for frame in range(60)])[:-1])

    assert lift(0.8) > lift(0.01) * 1.4


@pytest.mark.parametrize("fps", [30, 60, 144])
def test_rust_trace_matches_frozen_positions(fps):
    samples = []
    for frame in range(fps * 20):
        t = frame / fps
        # Continuous beats, soft music after loud music and a silent tail.
        peak = (0.8 if t < 4 else 0.012) if t < 14 and t % 0.5 < 0.08 else 0.0
        samples.append((peak, 1 / fps))
    samples += [(p, d) for p in [math.nan, math.inf, -math.inf, -1, 2, 0.002, 0.003]
                for d in [math.nan, math.inf, -1, 0, 1e-300, 0.03, 10]]
    expected = json.loads((ROOT / "tests/baselines/music_trace.json").read_text(encoding="utf-8"))
    actual = trace(samples)
    assert actual[:-1] == pytest.approx(expected[str(fps)], abs=1e-11, rel=1e-11)
    assert actual[-1] == pytest.approx(expected["reset"], abs=1e-11)


def peer_command(process, line):
    process.stdin.write(line + "\n")
    process.stdin.flush()
    return process.stdout.readline().strip()


def test_multiple_process_consumers_survive_producer_crash_and_generation_restart(tmp_path):
    binary = native_binary("level_peer", True)
    path = tmp_path / "level"
    processes = []

    def start(mode, target=path):
        process = subprocess.Popen([str(binary), mode, str(target)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.append(process)
        assert process.stdout.readline().strip() == "READY"
        return process

    try:
        producer = start("producer")
        readers = [start("consumer") for _ in range(4)]
        assert peer_command(producer, "0.75 1000") == "true"
        assert [float(peer_command(r, "1000")) for r in readers] == [0.75] * 4
        producer.stdin.write("abort\n")
        producer.stdin.flush()
        assert producer.wait(timeout=5) == 13
        assert [float(peer_command(r, "1251")) for r in readers] == [0.0] * 4
        # The next generation can run while old consumers are still mapped.
        new = start("producer", tmp_path / "next-level")
        assert peer_command(new, "0.25 1400") == "true"
        assert path.exists()
        for reader in readers:
            reader.stdin.close()
            assert reader.wait(timeout=5) == 0
        assert not path.exists()
    finally:
        for process in processes:
            if process.poll() is None:
                process.stdin.close()
                process.wait(timeout=5)


def test_native_service_pipe_eof_cleans_mapping_without_gui_or_python(tmp_path):
    binary = native_binary("bandori-pet-native")
    path = tmp_path / "音楽.shm"
    process = subprocess.Popen([str(binary), "--music-service", str(path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() == b"READY"
        assert path.stat().st_size == 40
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        assert not path.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_native_service_exits_after_parent_crashes(tmp_path):
    binary = native_binary("bandori-pet-native")
    path = tmp_path / "parent-crash.shm"
    parent = subprocess.run([sys.executable, "-c", (
        "import os,subprocess,sys; "
        "p=subprocess.Popen([sys.argv[1],'--music-service',sys.argv[2]],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL); "
        "assert p.stdout.readline().strip()==b'READY'; "
        "print(p.pid,flush=True); os._exit(0)"
    ), str(binary), str(path)], capture_output=True, text=True, check=True, timeout=10)
    assert int(parent.stdout.strip()) > 0
    deadline = time.monotonic() + 5
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not path.exists()


def test_native_manager_restart_disable_and_no_periodic_python_work(tmp_path):
    with running(tmp_path) as host:
        pet = host.pet()
        host.call("config.patch", changes={"music_bounce_enabled": True})
        if os.name != "nt":
            assert all(c["kind"] != "music" for c in host.status()["children"])
            return
        pid = host.child("music")
        first = music_path(host, pet)
        host.call("config.patch", changes={"music_bounce_enabled": True})
        assert host.child("music") == pid
        host.children[pid].kill()
        next_pid = host.child("music", different=pid)
        second = music_path(host, pet, previous=str(first))
        assert first != second and not first.exists()
        assert any(json.loads(s.split("\t")[1])["path"] is None
                   for s in host.recorded(pet, "control", "NATIVE_MUSIC_SOURCE\t"))
        assert len(host.status()["children"]) == 2
        assert host.child("music") == next_pid
        host.call("config.patch", changes={"music_bounce_enabled": False})
        host.until(lambda s: all(c["kind"] != "music" for c in s["children"]))
        assert not second.exists() and not host.children[next_pid].is_running()


def test_unsupported_platform_starts_no_service(tmp_path, monkeypatch):
    from bandori_audio.music_bounce import music_bounce_supported

    for platform in ("linux", "darwin", "win32"):
        with monkeypatch.context() as context:
            context.setattr(sys, "platform", platform)
            assert music_bounce_supported() == (platform == "win32")
    with running(tmp_path, config=dict(music_bounce_enabled=True, hide_live2d_model=True)) as host:
        host.pet()
        assert all(c["kind"] != "music" for c in host.status()["children"])


def test_repeated_startup_failure_is_bounded_and_disable_revokes_retries(tmp_path):
    with running(tmp_path, plans=("music.fail",)) as host:
        host.pet()
        host.call("runtime.subscribe", topics=["process.exited"])
        host.call("config.patch", changes={"music_bounce_enabled": True})
        if os.name != "nt":
            assert all(c["kind"] != "music" for c in host.status()["children"])
            return
        host.until(lambda _: len(host.events) >= 4, timeout=12)
        time.sleep(1.2)
        assert all(c["kind"] != "music" for c in host.status()["children"])
        assert [e["data"]["kind"] for e in host.events] == ["music"] * 4
        host.call("config.patch", changes={"music_bounce_enabled": False})
        (host.fixture / "music.fail").unlink()
        host.call("config.patch", changes={"music_bounce_enabled": True})
        assert music_path(host, host.pet()).is_file()
