"""Cross-check Protocol v1 independently of the application RPC implementation."""
from __future__ import annotations

import json
import os
import struct
import uuid
from pathlib import Path

import pytest
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from bandori_core import _pet_plugin
from plugin_system import protocol

GOLDEN = Path(__file__).resolve().parents[1] / "native/pet_backend/crates/pet-plugin-rpc/tests/v1.json"


def test_rpc_v1_stdlib_and_native_frames() -> None:
    assert protocol.FrameDecoder is _pet_plugin.FrameDecoder
    assert protocol.encode_message is _pet_plugin.encode_message
    decoder = protocol.FrameDecoder()
    stream = bytearray()
    messages = []
    for case in json.loads(GOLDEN.read_text(encoding="utf-8")):
        message = case["message"]
        messages.append(message)
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        frame = struct.pack(">I", len(payload)) + payload
        assert frame.hex() == case["frame"]
        native = protocol.encode_message(message)
        assert struct.unpack(">I", native[:4])[0] == len(native) - 4
        assert json.loads(native[4:]) == message
        stream.extend(frame)
    assert decoder.feed(bytes(stream)) == messages
    assert [m for byte in stream for m in decoder.feed(bytes([byte]))] == messages
    decoder.finish()


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
def test_rpc_rejects_nonfinite(invalid: float) -> None:
    message = protocol.event_message("x", [invalid])
    with pytest.raises(ValueError):
        protocol.encode_message(message)
    payload = json.dumps(message).encode()
    with pytest.raises(protocol.ProtocolError):
        protocol.FrameDecoder().feed(struct.pack(">I", len(payload)) + payload)


def test_rpc_eof_and_fatal_frame() -> None:
    decoder = protocol.FrameDecoder()
    assert decoder.feed(b"\0\0") == []
    with pytest.raises(protocol.ProtocolError):
        decoder.finish()
    with pytest.raises(protocol.ProtocolError):
        decoder.feed(b"\0\0")
    with pytest.raises(protocol.ProtocolError):
        decoder.feed(protocol.encode_message(protocol.event_message("ping")))


def test_rpc_nested_callback_and_disconnect() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    server = QLocalServer()
    client = QLocalSocket()
    try:
        assert server.listen("rpc-" + uuid.uuid4().hex)
        client.connectToServer(server.serverName())
        assert client.waitForConnected(1000)
        assert server.waitForNewConnection(1000)
        socket = server.nextPendingConnection()
        host = protocol.RpcPeer(socket)
        remote = protocol.RpcPeer(client)
        host.register_handler("nested", lambda p: host.call("callback.invoke", p, timeout_ms=1000))
        remote.register_handler("callback.invoke", lambda p: p["payload"])
        assert remote.call("nested", {"payload": "测试💖"}, timeout_ms=3000) == "测试💖"
        with pytest.raises(protocol.RpcRemoteError) as exc:
            remote.call("unknown", timeout_ms=1000)
        assert exc.value.code == "method_not_found"
        socket.abort()
        app.processEvents()
        assert not remote._pending
    finally:
        client.abort()
        server.close()


def test_rpc_timeout_and_disconnect_cleanup() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    server = QLocalServer()
    client = QLocalSocket()
    try:
        assert server.listen("rpc-" + uuid.uuid4().hex)
        client.connectToServer(server.serverName())
        assert client.waitForConnected(1000)
        assert server.waitForNewConnection(1000)
        socket = server.nextPendingConnection()
        remote = protocol.RpcPeer(client)
        with pytest.raises(TimeoutError):
            remote.call("no.response", timeout_ms=25)
        assert not remote._pending
        socket.readAll()
        socket.readyRead.connect(socket.abort)
        with pytest.raises(protocol.RpcRemoteError) as exc:
            remote.call("close", timeout_ms=1000)
        assert exc.value.code == "disconnected"
        assert not remote._pending
        app.processEvents()
    finally:
        client.abort()
        server.close()


def test_response_matches_before_immediate_disconnect() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    server = QLocalServer()
    client = QLocalSocket()
    try:
        assert server.listen("rpc-" + uuid.uuid4().hex)
        client.connectToServer(server.serverName())
        assert client.waitForConnected(1000)
        assert server.waitForNewConnection(1000)
        socket = server.nextPendingConnection()
        remote = protocol.RpcPeer(client)
        decoder = protocol.FrameDecoder()

        def reply_then_close() -> None:
            for message in decoder.feed(bytes(socket.readAll())):
                frame = protocol.encode_message(protocol.response_message(message["id"], result=True))
                socket.write(frame)
                socket.flush()
                socket.disconnectFromServer()

        socket.readyRead.connect(reply_then_close)
        assert remote.call("plugin.shutdown", timeout_ms=2000) is True
        app.processEvents()
        assert not remote._pending
    finally:
        client.abort()
        server.close()


def test_wasm_auth_deadline(tmp_path: Path) -> None:
    """A silent host must not strand a worker before guest activation."""
    import subprocess

    from bandori_core.process_utils import hidden_subprocess_kwargs
    from plugin_system.wasm_worker import PluginError, worker_path

    try:
        worker = worker_path()
    except PluginError as exc:
        pytest.skip(str(exc))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    server = QLocalServer()
    assert server.listen("rpc-" + uuid.uuid4().hex)
    try:
        env = dict(os.environ, BANDORI_PLUGIN_RPC_NAME=server.fullServerName(),
                   BANDORI_PLUGIN_RPC_TOKEN="test-only")
        with subprocess.Popen(
            [worker, "--run", tmp_path, "test.wasm", "org.sample"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            **hidden_subprocess_kwargs(),
        ) as child:
            try:
                assert server.waitForNewConnection(3000)
                socket = server.nextPendingConnection()
                decoder = protocol.FrameDecoder()
                while True:
                    assert socket.bytesAvailable() or socket.waitForReadyRead(2000)
                    messages = decoder.feed(bytes(socket.readAll()))
                    if messages:
                        break
                assert messages == [protocol.request_message(
                    "auth", {"role": "plugin", "plugin_id": "org.sample", "token": "test-only"}, "1"
                )]
                _, err = child.communicate(timeout=10)
                assert child.returncode == 70
                assert b"WASM host RPC timed out" in err
            finally:
                if child.poll() is None:
                    child.kill()
        app.processEvents()
    finally:
        server.close()


def test_async_receipts_ignore_cancelled_and_late_frames_and_fail_on_disconnect():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    from PySide6.QtTest import QTest

    server = QLocalServer()
    client = QLocalSocket()
    try:
        assert server.listen("rpc-" + uuid.uuid4().hex)
        client.connectToServer(server.serverName())
        assert client.waitForConnected(1000)
        assert server.waitForNewConnection(1000)
        socket = server.nextPendingConnection()
        peer = protocol.RpcPeer(client)
        received = []

        def done(result, error):
            received.append((result, error))

        cancelled = peer.call_async("ignored", None, done)
        peer.cancel(cancelled)
        peer.cancel(cancelled)
        late = peer.call_async("slow", None, done, timeout_ms=15)
        assert not received
        QTest.qWait(60)
        assert len(received) == 1 and isinstance(received[0][1], TimeoutError)
        current = peer.call_async("live", None, done)
        for key, result in ((cancelled, "ignored"), (late, "expired"), (current, "confirmed"), (current, "duplicate")):
            socket.write(protocol.encode_message(protocol.response_message(key, result=result)))
        socket.flush()
        for _ in range(100):
            if len(received) == 2:
                break
            QTest.qWait(5)
        assert received[1:] == [("confirmed", None)]
        peer.call_async("disconnect", None, done)
        socket.abort()
        for _ in range(100):
            if len(received) == 3:
                break
            QTest.qWait(5)
        assert received[2][0] is None and received[2][1].code == "disconnected"
        peer.dispose()
        app.processEvents()
        assert len(received) == 3 and not peer._async and not peer._pending
    finally:
        client.abort()
        server.close()
