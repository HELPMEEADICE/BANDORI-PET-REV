"""Real Rust transport in a CPython owner. No mock queues or Qt timer pump."""
from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

import pytest

from bandori_core import _pet_ipc as native
from bandori_core.shared_memory_ipc import decode_ipc_envelope, encode_ipc_envelope

ROOT = Path(__file__).resolve().parents[1]


def traffic_binary():
    root = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "native/pet_backend/target"))
    path = root / "debug/examples" / ("router_load.exe" if os.name == "nt" else "router_load")
    assert path.is_file(), "Build pet-ipc --example router_load first"
    return path


def test_native_traffic_completes_while_python_holds_gil_and_does_not_drain(tmp_path):
    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    with closing(native.NativeRouter(paths, "owner", ["SETTINGS"])) as router:
        with closing(native.NativeQueue.attach(paths[1])) as sender:
            assert sender.publish(encode_ipc_envelope("oneshot", "SETTINGS\t{}", reliable=True))
            router.sync()
            assert router.wait_ready()
        # Both publishing and observing are done in Rust. Keep an outstanding
        # notification unacknowledged and do not start a Qt application.
        with subprocess.Popen([traffic_binary(), *paths, "3", "60", "1"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8") as process:
            if os.name == "nt":
                ctypes.PyDLL("kernel32.dll").Sleep(2000)
            else:
                ctypes.PyDLL(None).sleep(2)
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, stderr
            report = json.loads(stdout)
        assert report["sent"] == 241
        assert report["received"] > 1
        assert not report["unexpected"] and not report["reliable_lost"]
        assert router.stats()["events"] == 1
        assert router.drain() == [("oneshot", "SETTINGS\t{}")]
        assert router.drain() == []
        for i in range(3):
            position = json.loads(router.position(f"pet-{i}"))
            assert position["instance"] == f"pet-{i}" and position["x"] == 60
    assert not any(path.exists() for path in paths)


def test_subscriptions_coalesce_only_interested_streams_and_stop_waiters(tmp_path):
    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    with closing(native.NativeRouter(paths, "owner", [])) as router:
        with closing(native.NativeQueue.attach(paths[0])) as source, \
                closing(native.NativeQueue.attach(paths[1])) as reliable:
            assert reliable.publish(encode_ipc_envelope("pet", "REGISTER\tPET\tc", reliable=True))
            router.sync()
            for x in range(20):
                pos = f'PEER_POS\t{{"character":"c","instance":"pet","x":{x},"w":10,"h":20}}'
                assert source.publish(encode_ipc_envelope("pet", pos))
                router.sync()
            assert not router.drain() and router.stats()["events"] == 0
            assert json.loads(router.position("pet"))["x"] == 19
            router.subscribe(["PEER_POS", "NATIVE_EVENT"])
            for x in range(20, 30):
                pos = f'PEER_POS\t{{"character":"c","instance":"pet","x":{x}}}'
                assert source.publish(encode_ipc_envelope("pet", pos))
                assert source.publish(encode_ipc_envelope("oneshot", "LIP\tc\t0.5"))
                router.sync()
            assert router.wait_ready()
            assert router.drain() == [("pet", pos)]
            assert router.stats()["coalesced"] == 9
        result = []
        waiter = threading.Thread(target=lambda: result.append(router.wait_ready()), daemon=True)
        waiter.start()
        router.close()
        waiter.join(5)
        assert result == [False] and not waiter.is_alive()
        with pytest.raises(RuntimeError):
            router.publish("SHUTDOWN")
    with closing(native.NativeRouter(paths, "fresh-owner", [])) as fresh:
        assert not fresh.peers() and not fresh.position("pet")


def test_late_terminal_drag_and_poke_do_not_loop_back(tmp_path):
    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    with closing(native.NativeRouter(paths, "owner", ["POKE_USER"])) as router, \
            closing(native.NativeQueue.attach(paths[0])) as source, \
            closing(native.NativeQueue.attach(paths[1])) as reliable, \
            closing(native.NativeQueue.attach(paths[2])) as out, \
            closing(native.NativeQueue.attach(paths[3])) as control:
        drag = '{"character":"c","instance":"pet","drag_id":"one","total_dx":6,"total_dy":9}'
        poke = 'POKE_USER\t{"source":"llm_tool","direction":"to_user","character":"c"}'
        for sender, line in [("pet", "REGISTER\tPET\tc"), ("chat", "REGISTER\tCHAT\tc"),
                             ("pet", "PEER_DRAG_END\t" + drag), ("chat", poke)]:
            assert reliable.publish(encode_ipc_envelope(sender, line, reliable=True))
        router.sync()
        assert source.publish(encode_ipc_envelope("pet", "PEER_DRAG\t" + drag))
        router.sync()
        assert out.read_available() == []
        end, notice = map(decode_ipc_envelope, control.read_available())
        assert (end.line, end.exclude_peer_id) == ("PEER_DRAG_END\t" + drag, "pet")
        assert (notice.line, notice.exclude_peer_id) == (poke, "chat")
        assert router.drain() == [("chat", poke)]
        assert not control.read_available()


def test_wizard_exit_waits_for_locked_reliable_batch_without_blocking_ui(tmp_path):
    import struct
    import time
    from bandori_core.settings_bus import SettingsIngress

    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    applied, exits = [], []
    child = object()
    with closing(native.NativeRouter(paths, "owner", ["SETTINGS", "LAUNCH"])) as router, \
            closing(native.NativeMemory.attach(paths[1])) as held:
        def dispatch():
            events = router.drain()
            for peer, line in events:
                if line == "SETTINGS_DRAINED":
                    ingress.drained(peer)
                else:
                    ingress.receive(line, peer)
            return bool(events)

        ingress = SettingsIngress(lambda line, peer: applied.append(line), dispatch,
                                  lambda: exits.append(True), notify_exit=router.settings_exited)
        peer = ingress.bind(child, first_run=True)
        batch = ["SETTINGS\t{}", "LAUNCH"]
        # Simulate a v1 producer stopped in a transaction, including the last
        # two commands. Its commit becomes visible only after releasing the lock.
        buf = bytearray(held.lock())
        try:
            size, = struct.unpack_from("<I", buf, 16)
            for seq, line in enumerate(batch):
                raw = encode_ipc_envelope(peer, line, reliable=True).encode()
                start = 28 + seq * (12 + size)
                struct.pack_into("<QI", buf, start, seq, len(raw))
                buf[start + 12:start + 12 + len(raw)] = raw
            struct.pack_into("<Q", buf, 20, len(batch))
            ingress.finished(child)
            time.sleep(.55)
            ingress.poll()
            assert ingress.process is child and not exits and not applied
        finally:
            held.unlock(buf)
        router.sync_settings()
        assert router.wait_ready()
        ingress.poll()
        assert applied == batch and ingress.process is None and not exits


def _run_qt_case(case, *args):
    # A QCoreApplication needs no desktop and must not outlive its test
    # in the same interpreter as tests that subsequently create widgets.
    code = f"import sys; from tests.test_native_router import {case.__name__}; {case.__name__}(*sys.argv[1:])"
    env = dict(os.environ, BANDORI_PET_IPC_SERVER_NAME="subscriber-" + uuid.uuid4().hex)
    result = subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT, env=env,
                            capture_output=True, timeout=20, text=True, encoding="utf-8")
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout.strip()


def test_native_session_qt_delivery_reentrancy_shutdown_and_restart():
    assert _run_qt_case(_qt_main).endswith("restarted")


def _qt_main():
    import threading
    import time
    from PySide6.QtCore import QCoreApplication
    from bandori_core import ipc_bus
    from bandori_core.main_ipc import MainIpc
    from bandori_core.settings_bus import SettingsIngress

    app = QCoreApplication([])
    ipc = MainIpc(app)
    for cycle in range(3):
        seen = []
        def read():
            assert threading.current_thread() is threading.main_thread()
            events = ipc.drain()
            assert events, "duplicate queued notice"
            seen.extend(line for _, line in events)
            if len(seen) == 1:
                assert ipc_bus.send_ipc_message("MODEL\ta\tb")
                ipc.sync()
                # Emulate a nested modal dialog consuming the second queued notification.
                until = time.monotonic() + 0.08
                while time.monotonic() < until:
                    app.processEvents()
                    time.sleep(.001)
            return bool(events)
        ingress = SettingsIngress(None, read, None)
        ipc.start(ingress.poll, {})
        try:
            assert ipc_bus.send_ipc_message("SETTINGS\t{}")
            until = time.monotonic() + 3
            while len(seen) < 2 and time.monotonic() < until:
                app.processEvents()
                time.sleep(.001)
            assert seen == ["SETTINGS\t{}", "MODEL\ta\tb"], seen
            assert ipc.plugins["peers"] == {}
            assert ipc.plugins["inbound"].is_attached()
            assert ipc_bus.send_ipc_message("AI_EVENT\t{}")
            ipc.sync()
            assert not ipc.drain()
        finally:
            ipc.close()
        assert not any(path.exists() for path in ipc_bus.main_queue_paths())
        assert not any(t.name == "IPC business events" for t in threading.enumerate())
    print("restarted")


def test_listener_start_failure_releases_session_and_allows_retry(tmp_path):
    assert _run_qt_case(_qt_listener_failure, tmp_path).endswith("released")


def _qt_listener_failure(directory):
    from unittest.mock import patch
    from PySide6.QtCore import QCoreApplication
    from bandori_core import main_ipc

    app = QCoreApplication([])
    ipc = main_ipc.MainIpc(app)
    paths = [Path(directory) / name for name in ("in", "reliable", "out", "control")]
    with patch.object(main_ipc, "main_queue_paths", return_value=paths):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("listener unavailable")):
            with pytest.raises(RuntimeError, match="listener unavailable"):
                ipc.start(lambda: None, {})
        assert ipc.router is None and not any(path.exists() for path in paths)
        ipc.start(lambda: None, {})
        ipc.close()
        ipc.close()
    assert not any(path.exists() for path in paths)
    assert not any(t.name == "IPC business events" for t in threading.enumerate())
    print("released")
