"""Exercise the real Rust process against Python's shared-memory queues."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

import pytest

from bandori_core.native_pet import native_executable, native_program_and_args
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, decode_ipc_envelope, encode_ipc_envelope


ROOT = Path(__file__).resolve().parents[1]


def test_native_launcher_imports_no_gui_or_lua_runtime():
    output = subprocess.check_output([sys.executable, "-c", (
        "import pet_process,sys; "
        "assert not any(k.startswith(('PySide6','lupa','OpenGL','bandori_live2d.live2d_lua')) for k in sys.modules); "
        "print('native launcher')"
    )], cwd=ROOT, text=True)
    assert output.strip() == "native launcher"


def test_missing_native_binary_has_build_instructions(monkeypatch, tmp_path):
    monkeypatch.setenv("BANDORI_PET_NATIVE", str(tmp_path / "missing.exe"))
    with pytest.raises(FileNotFoundError, match="cargo build"):
        native_executable(ROOT)


def test_legacy_entry_replaces_itself_and_does_not_request_restart(tmp_path, monkeypatch):
    import pet_process
    program = tmp_path / "renderer"
    program.touch()
    monkeypatch.setenv("BANDORI_PET_NATIVE", str(program))
    calls = []
    monkeypatch.setattr(pet_process.os, "execv", lambda path, args: calls.append((path, args)))
    pet_process.main([
        "--assets-root", str(tmp_path), "--root", str(tmp_path),
        "--character", "愛音", "--costume", "制服", "--index", "2",
        "--model-path", "model.json", "--model-format", "moc3", "--group-characters", "愛音,楽奈",
    ])
    (path, args), = calls
    assert path == args[0] == str(program.resolve())
    assert args[args.index("--parent-pid") + 1] == str(os.getppid())
    assert args[args.index("--root") + 1] == str(tmp_path)
    assert args[args.index("--index") + 1] == "2"
    assert args[args.index("--character") + 1] == "愛音"
    assert args[args.index("--model-path") + 1] == "model.json"
    assert "--restart-command" not in args


def test_music_updates_cannot_fill_the_reliable_command_queue():
    from bandori_core.ipc_bus import is_reliable_ipc_line
    assert not is_reliable_ipc_line('NATIVE_CONTROL\t{"character":"kasumi","command":"music_scale","scale":1.0}')
    assert is_reliable_ipc_line('NATIVE_CONTROL\t{"character":"kasumi","command":"snapshot","path":"frame.png"}')


def _clean_headless_stderr(stderr, platform):
    if not stderr:
        return True
    # Xvfb lacks an XSETTINGS provider. Accept only this single winit diagnostic.
    return platform == "linux" and re.fullmatch(
        rb"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z +WARN +"
        rb"winit::platform_impl::linux::x11::xdisplay: error setting XSETTINGS; "
        rb"Xft options won't reload automatically\n?",
        re.sub(rb"\x1b\[[0-9;]*m", b"", stderr),
    ) is not None


def test_headless_stderr_only_allows_the_linux_xsettings_warning():
    warning = (b"\x1b[2m2026-12-12T07:29:46.505178Z\x1b[0m \x1b[33m WARN\x1b[0m "
               b"\x1b[2mwinit::platform_impl::linux::x11::xdisplay\x1b[0m\x1b[2m:\x1b[0m "
               b"error setting XSETTINGS; Xft options won't reload automatically\n")
    assert _clean_headless_stderr(warning, "linux")
    assert not _clean_headless_stderr(warning, "win32")
    assert not _clean_headless_stderr(warning * 2, "linux")
    assert not _clean_headless_stderr(warning + b"native IPC: disconnected\n", "linux")
    assert not _clean_headless_stderr(warning.replace(b"WARN", b"ERROR"), "linux")


def test_headless_pet_registering_after_shutdown_exits_cooperatively(tmp_path, monkeypatch):
    from contextlib import ExitStack, closing
    from bandori_core import ipc_bus as bus

    try:
        native_executable(ROOT)
    except FileNotFoundError:
        pytest.skip("Build native/pet_backend before running native integration tests")
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "late-pet-" + uuid.uuid4().hex)
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf8")
    program, args = native_program_and_args(ROOT, "test", "test", "missing.model3.json",
                                            config_path=config, data_dir=tmp_path)
    args[args.index("--assets-root") + 1] = str(tmp_path)
    assert "--restart-command" not in args
    with ExitStack() as stack:
        router = stack.enter_context(closing(bus.NativeRouter(bus.main_queue_paths(), "main", ["REGISTER", "UNREGISTER"])))
        inbound = stack.enter_context(closing(SharedMemoryLineQueue.attach(bus.ipc_reliable_inbound_queue_key())))
        assert router.publish("SHUTDOWN")  # The native binary has not even started.
        process = subprocess.Popen([program, *args, "--headless"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = process.communicate(timeout=5)
            assert process.returncode == 0, (process.returncode, out, err)
            assert _clean_headless_stderr(err, sys.platform), err
            router.sync()
            peer_id = f"native-pet-{process.pid}"
            assert router.stats()["shutdown_replies"] == 1
            assert router.drain() == [(peer_id, "REGISTER\tPET\ttest"), (peer_id, "UNREGISTER\tPET\ttest")]
            assert not router.has_pet()
            assert sum(
                frame.sender_id == peer_id and frame.line == "UNREGISTER\tPET\ttest"
                for frame in map(decode_ipc_envelope, inbound.read_available())
            ) == 1, (out, err)
        finally:
            if process.poll() is None:
                process.kill()
                out, err = process.communicate()
                pytest.fail(f"native pet required forced cleanup; stdout={out!r}, stderr={err!r}")


@pytest.fixture
def backend(tmp_path):
    try:
        binary = native_executable(ROOT)
    except FileNotFoundError:
        pytest.skip("Build native/pet_backend before running native integration tests")
    from bandori_core.mapped_memory import queue_file_path
    queues = [SharedMemoryLineQueue.create("native-test-" + uuid.uuid4().hex, slot_count=32) for _ in range(4)]
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "fps": 120, "opacity": 0.8,
        "models": [{"character": "愛音", "costume": "制服", "path": "missing.model3.json",
                    "window_x": -150, "default_motion": "idle"}],
    }), encoding="utf-8")
    _, args = native_program_and_args(ROOT, "愛音", "制服", "missing.model3.json", config_path=config, data_dir=tmp_path)
    flags = ["--inbound", "--reliable-inbound", "--broadcast", "--control"]
    for flag, queue in zip(flags, queues):
        args[args.index(flag) + 1] = str(queue_file_path(queue.key))
    args.extend(["--headless", "--exit-after", "15"])
    process = subprocess.Popen([str(binary), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=os.environ.copy())
    pending = []

    def receive(event, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for queue in queues[:2]:
                for line in queue.read_available():
                    envelope = decode_ipc_envelope(line)
                    if envelope.line.startswith("NATIVE_EVENT\t"):
                        pending.append(json.loads(envelope.line.split("\t", 1)[1]))
            for index, item in enumerate(pending):
                if item["event"] == event:
                    return pending.pop(index)["data"]
            if process.poll() is not None:
                pytest.fail("native exited: " + process.communicate(timeout=1)[1].decode(errors="replace"))
            time.sleep(0.01)
        pytest.fail(f"native event {event} timed out")

    def send(line, reliable=True):
        assert queues[3 if reliable else 2].publish(encode_ipc_envelope("test-controller", line, reliable=reliable))

    try:
        assert receive("ready")["backend"] == "neocari"
        yield process, send, receive, queues, config
    finally:
        if process.poll() is None:
            send("SHUTDOWN")
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
        for queue in queues:
            queue.close()


def test_real_rust_process_preserves_settings_unicode_and_control_lane(backend):
    process, send, receive, queues, config_path = backend
    original = config_path.read_bytes()
    assert receive("presentation") == {"visible": False, "pressed": False}
    # Simulate a consumer which missed the edge: even an idle headless instance reaffirms it.
    assert receive("presentation", timeout=3) == {"visible": False, "pressed": False}
    # Fill the lossy channel; settings and shutdown have their own queue.
    for index in range(100):
        send('PEER_POS\t' + json.dumps({"character": "kasumi", "x": index, "y": 0}), reliable=False)
    send('SETTINGS\t' + json.dumps({"fps": 60, "opacity": 0.45, "dark_theme": True,
        "model_action_settings": {"愛音\t制服": {"default_motion": "smile01", "click_motion_actions": {"head": {"motion": "bye01", "expression": "smile"}}}}}, ensure_ascii=False))
    send('LIP\t愛音\t0.7\t-0.2')
    send('NATIVE_CONTROL\t' + json.dumps({"character": "愛音", "command": "status"}, ensure_ascii=False))
    state = receive("status")
    assert state["fps"] == 60
    assert state["opacity"] == pytest.approx(0.45)
    assert state["mouth"] == pytest.approx([0.7, -0.2])
    assert state["models"][0]["character"] == "愛音"
    assert state["models"][0]["default_motion"] == "smile01"
    assert state["models"][0]["window_placement"]["x"] == -150
    send('SETTINGS\t{"model_action_settings": {}, "opacity": "bad"}')
    send('NATIVE_CONTROL\t' + json.dumps({"character": "愛音", "command": "status"}, ensure_ascii=False))
    updated = receive("status")
    assert updated["models"][0]["default_motion"] == "idle"
    assert updated["models"][0]["window_placement"]["x"] == -150
    assert updated["fps"] == 60
    assert updated["opacity"] == 1.0
    assert config_path.read_bytes() == original  # Rust is never a second config writer.
    send("SHUTDOWN")
    process.communicate(timeout=5)
    assert process.returncode == 0


def test_rust_ignores_non_target_commands_and_malformed_settings(backend):
    _, send, receive, _, _ = backend
    send('SETTINGS\t[]')
    send('SETTINGS\t' + json.dumps({"fps": "bad", "opacity": 0.6, "model_action_settings": []}))
    send('LIP\tother\t1.0')
    send('NATIVE_CONTROL\t' + json.dumps({"character": "愛音", "command": "status"}, ensure_ascii=False))
    state = receive("status")
    assert state["fps"] == 120
    assert state["opacity"] == pytest.approx(0.6)
    assert state["mouth"][0] == 0.0


@pytest.mark.parametrize(
    "index,already_recovered,graceful,expect_restart",
    [(0, False, False, True), (1, False, False, False),
     (0, True, False, False), (0, False, True, False)],
    ids=["leader", "follower", "crash-loop", "shutdown"],
)
def test_renderer_only_recovers_a_dead_owner_once(
    tmp_path, index, already_recovered, graceful, expect_restart,
):
    """Keep a handle open to a Windows process exiting with STILL_ACTIVE's numeric value."""
    from contextlib import ExitStack, closing
    from bandori_core.mapped_memory import queue_file_path

    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf8")
    record = tmp_path / "恢复 日志.json"
    marker = "BANDORI_PET_RESTARTED_FROM_CHILD"
    env = dict(os.environ, BANDORI_PET_IPC_SERVER_NAME="private-" + uuid.uuid4().hex)
    env[marker] = str(int(already_recovered))
    script = (
        "import json, os, pathlib, sys; "
        "assert 'BANDORI_PET_IPC_SERVER_NAME' not in os.environ; "
        "assert os.environ['BANDORI_PET_RESTARTED_FROM_CHILD'] == '1'; "
        "r=pathlib.Path(sys.argv[1]); "
        "assert pathlib.Path.cwd()==r.parent; "
        "r.with_suffix('.tmp').write_text(json.dumps(sys.argv[2:]), encoding='utf-8'); "
        "r.with_suffix('.tmp').replace(r)"
    )
    restart = [sys.executable, ["-I", "-c", script, str(record), "桌宠", "two words"]]
    with ExitStack() as stack:
        queues = [stack.enter_context(closing(SharedMemoryLineQueue.create(
            "owner-test-" + uuid.uuid4().hex, slot_count=32))) for _ in range(4)]
        owner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys; sys.stdin.readline(); sys.exit(259)"],
            stdin=subprocess.PIPE,
        ))
        stack.callback(owner.kill)
        program, args = native_program_and_args(
            ROOT, "test", "test", "missing.model3.json", config_path=config,
            data_dir=tmp_path, index=index, parent_pid=owner.pid,
        )
        args[args.index("--assets-root") + 1] = str(tmp_path)
        for flag, lane in zip(("--inbound", "--reliable-inbound", "--broadcast", "--control"), queues):
            args[args.index(flag) + 1] = str(queue_file_path(lane.key))
        args.extend(["--headless", "--restart-command", json.dumps(restart)])
        pet = stack.enter_context(subprocess.Popen(
            [program, *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))
        stack.callback(pet.kill)
        deadline = time.monotonic() + 8
        while True:
            lines = [decode_ipc_envelope(frame).line for frame in queues[1].read_available()]
            if any(line.startswith("NATIVE_EVENT\t") and json.loads(line.partition("\t")[2])["event"] == "ready"
                   for line in lines):
                break
            assert pet.poll() is None, pet.communicate()
            assert time.monotonic() < deadline, lines
            time.sleep(0.01)
        if graceful:
            assert queues[3].publish(encode_ipc_envelope("test", "SHUTDOWN", reliable=True))
        else:
            owner.communicate(b"exit\n", timeout=5)
            assert owner.returncode == (259 if os.name == "nt" else 3)
        out, err = pet.communicate(timeout=5)
        assert pet.returncode == 0, (out, err)
        lines = [decode_ipc_envelope(frame).line for frame in queues[1].read_available()]
        assert lines.count("UNREGISTER\tPET\ttest") == 1
        if expect_restart:
            deadline = time.monotonic() + 5
            while not record.is_file() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert json.loads(record.read_text("utf8")) == ["桌宠", "two words"]
        elif already_recovered:
            assert b"suppressing restart" in err
        assert record.exists() == expect_restart
