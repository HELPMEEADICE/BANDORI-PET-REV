"""Real Rust owner, low-level transport and Qt subscriber integration."""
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

    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    with closing(native.NativeRouter(paths, "owner", ["SETTINGS", "LAUNCH"])) as router, \
            closing(native.NativeMemory.attach(paths[1])) as held:
        peer = "owned-settings-" + uuid.uuid4().hex
        batch = ["SETTINGS\t{}", "LAUNCH"]
        # Simulate an already-started transaction whose last commands become
        # visible after the producer exits and its mapping lock is released.
        buf = bytearray(held.lock())
        try:
            size, = struct.unpack_from("<I", buf, 16)
            for seq, line in enumerate(batch):
                raw = encode_ipc_envelope(peer, line, reliable=True).encode()
                start = 28 + seq * (12 + size)
                struct.pack_into("<QI", buf, start, seq, len(raw))
                buf[start + 12:start + 12 + len(raw)] = raw
            struct.pack_into("<Q", buf, 20, len(batch))
            router.settings_exited(peer)
            time.sleep(.55)
            assert not router.drain()
        finally:
            held.unlock(buf)
        router.sync_settings()
        assert router.wait_ready()
        assert router.drain() == [(peer, cmd) for cmd in (*batch, "SETTINGS_DRAINED")]
        assert not router.drain()


def test_private_wizard_commit_survives_exit_and_stalled_shared_lane(tmp_path):
    from bandori_core.mapped_memory import queue_file_path
    from bandori_core.shared_memory_ipc import make_shared_memory_key
    from tests.native_settings import active_settings

    with active_settings(tmp_path, first_run=True) as session:
        host = session.host
        locator, = tmp_path.glob("bandori-ipc-*/*.session")
        key = make_shared_memory_key(locator.read_text(encoding="utf-8"), "main-reliable-in")
        path = locator.with_name(queue_file_path(key).name)
        assert host.status()["wizard"]
        with closing(native.NativeMemory.attach(path)) as held:
            buf = held.lock()
            try:
                patch = dict(character="anon", costume="casual",
                             models=[dict(character="anon", costume="casual")])
                host.write(session.pid, "SETTINGS\t" + json.dumps(patch), "LAUNCH", dict(op="exit"))
                state = host.until(lambda s: all(c["kind"] != "settings" for c in s["children"]))
                assert state["wizard"] and host.saved()["models"] == patch["models"]
                assert host.call("config.get", key="costume")["value"] == "casual"
                assert not any("IPC sync failed" in line for line in host.errors)
            finally:
                held.unlock(buf)
        host.until(lambda s: not s["wizard"])
        assert host.pet() and host.proc.poll() is None


def test_native_session_qt_delivery_reentrancy_shutdown_and_restart(tmp_path):
    # Exercise a real Qt nested event loop without sharing QApplication state
    # with other GUI tests in this interpreter.
    code = "from tests.test_native_router import _qt_subscriber; import sys; _qt_subscriber(sys.argv[1])"
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=ROOT, capture_output=True,
                            timeout=35, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.strip().endswith("restarted")


def _qt_subscriber(directory):
    from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, Qt, QTimer, Signal
    from bandori_core.runtime_client import RuntimeClient
    from tests.native_runtime import running
    import time

    class Delivery(QObject):
        changed = Signal(str, object)

    class Output:
        def write(self, data):
            host.write(child, data.decode().rstrip("\n"))

        def flush(self):
            pass

    app = QCoreApplication([])
    for cycle in range(3):
        seen, futures = [], []
        with running(Path(directory) / str(cycle), options=("--settings",)) as host:
            child = host.child("settings")
            host.pet()
            delivery = Delivery()
            client = RuntimeClient(Output(), lambda _: None, event=delivery.changed.emit)
            offset = 0

            def deliver_events():
                nonlocal offset
                frames = host.recorded(child, "stdin", "RUNTIME\t")
                for msg in frames[offset:]:
                    offset += 1
                    client.receive(msg)

            def consume(topic, event):
                seen.append((topic, event["changes"], threading.current_thread()))
                if len(seen) == 1:
                    futures.append(client.request("config.patch", {"changes": {"fps": 89}})[1])
                    nested = QEventLoop()
                    QTimer.singleShot(120, nested.quit)
                    nested.exec()

            delivery.changed.connect(consume, Qt.ConnectionType.QueuedConnection)
            timer = QTimer()
            timer.timeout.connect(deliver_events)
            timer.start(5)
            try:
                futures.append(client.request("runtime.subscribe", {"topics": ["configuration.changed"]})[1])
                futures.append(client.request("config.patch", {"changes": {"fps": 88}})[1])
                until = time.monotonic() + 4
                while time.monotonic() < until and (len(seen) < 2 or not all(f.done() for f in futures)):
                    app.processEvents()
                    time.sleep(.002)
                assert len(futures) == 3
                for result in futures:
                    result.result(0)
                assert seen == [("configuration.changed", {"fps": fps}, threading.main_thread())
                                for fps in [88, 89]]
                assert host.saved()["fps"] == 89
                assert not host.call("diagnostics.ipc")["event_overflow"]
            finally:
                timer.stop()
                client.close()
            assert not client._writer.is_alive()
        assert not list(host.root.rglob("*.shm"))
        assert not list(host.root.rglob("*.session"))
    print("restarted")


def test_listener_start_failure_releases_session_and_allows_retry(tmp_path):
    blocker = tmp_path / "block"
    blocker.write_bytes(b"preserve")
    paths = [tmp_path / name for name in ("in", "reliable", "out", "control")]
    # Failure creating the last queue occurs after both wake listeners exist.
    with pytest.raises(RuntimeError):
        native.NativeRouter([*paths[:3], blocker / "control"], "owner", [])
    assert not any(path.exists() for path in paths)
    assert blocker.read_bytes() == b"preserve"
    with closing(native.NativeRouter(paths, "owner", ["SETTINGS"])) as router:
        with closing(native.NativeQueue.attach(paths[1])) as writer:
            assert writer.publish(encode_ipc_envelope("sender", "SETTINGS\t{}", reliable=True))
            router.sync_settings()
            assert router.drain() == [("sender", "SETTINGS\t{}")]
        router.close()
    assert not any(path.exists() for path in paths)
