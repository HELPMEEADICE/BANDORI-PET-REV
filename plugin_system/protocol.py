from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, Signal
from PySide6.QtNetwork import QLocalSocket


from bandori_core._pet_plugin import (
    PROTOCOL_VERSION as PROTOCOL_VERSION, MAX_MESSAGE_BYTES as MAX_MESSAGE_BYTES,
    FrameDecoder as FrameDecoder, ProtocolError as ProtocolError,
    encode_message as encode_message, PendingRequests,
)


class RpcRemoteError(RuntimeError):
    def __init__(self, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


def request_message(method: str, params: Any = None, request_id: str | None = None) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "id": request_id or uuid.uuid4().hex,
        "kind": "request",
        "method": str(method),
        "params": {} if params is None else params,
    }


def event_message(method: str, params: Any = None) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "kind": "event",
        "method": str(method),
        "params": {} if params is None else params,
    }


def response_message(
    request_id: str,
    *,
    result: Any = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message = {
        "v": PROTOCOL_VERSION,
        "id": str(request_id),
        "kind": "response",
    }
    if error is None:
        message["result"] = result
    else:
        message["error"] = error
    return message


@dataclass
class _PendingCall:
    loop: QEventLoop
    result: Any = None
    error: dict[str, Any] | None = None
    finished: bool = False


class RpcPeer(QObject):
    message_received = Signal(object)
    request_received = Signal(object)
    event_received = Signal(object)
    disconnected = Signal()
    protocol_failed = Signal(str)

    def __init__(self, socket: QLocalSocket, parent: QObject | None = None):
        super().__init__(parent)
        self.socket = socket
        self._disposed = False
        socket.setReadBufferSize(MAX_MESSAGE_BYTES + 4)
        self.decoder = FrameDecoder()
        self.handlers: dict[str, Callable[[Any], Any]] = {}
        self._requests = PendingRequests()
        self._pending: dict[str, _PendingCall] = {}
        self._async: dict[str, tuple[QTimer, Callable[[Any, Exception | None], None]]] = {}
        # Leave the readyRead signal before callbacks can enter a nested RPC loop.
        socket.readyRead.connect(self._read_available, Qt.ConnectionType.QueuedConnection)
        socket.disconnected.connect(self._on_disconnected)

    @property
    def connected(self) -> bool:
        return not self._disposed and self.socket.state() == QLocalSocket.LocalSocketState.ConnectedState

    def dispose(self) -> None:
        """Release an owned connection, including handlers capturing its owner."""
        if self._disposed:
            return
        self._disposed = True
        self.handlers.clear()
        self._cancel_waiters()
        self.socket.abort()
        self.socket.deleteLater()
        self.deleteLater()

    def register_handler(self, method: str, handler: Callable[[Any], Any]) -> None:
        self.handlers[str(method)] = handler

    def send(self, message: dict[str, Any]) -> None:
        if not self.connected:
            raise ProtocolError("Plugin RPC peer is disconnected")
        frame = encode_message(message)
        if self.socket.bytesToWrite() > 4 * MAX_MESSAGE_BYTES:
            raise ProtocolError("Plugin RPC output buffer is full")
        if self.socket.write(frame) != len(frame):
            raise ProtocolError("Plugin RPC socket could not queue the complete frame")
        self.socket.flush()

    def notify(self, method: str, params: Any = None) -> None:
        self.send(event_message(method, params))

    def call(self, method: str, params: Any = None, *, timeout_ms: int = 10_000) -> Any:
        if timeout_ms <= 0:
            raise ValueError("RPC timeout must be positive")
        message = request_message(method, params)
        request_id = message["id"]
        loop = QEventLoop()
        pending = _PendingCall(loop=loop)
        self._requests.begin(request_id, int(timeout_ms))
        self._pending[request_id] = pending
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        try:
            self.send(message)
            timer.start(int(timeout_ms))
            if not pending.finished:
                loop.exec()
            if not pending.finished:
                raise TimeoutError(f"Plugin RPC call timed out: {method}")
            if pending.error is not None:
                raise RpcRemoteError(
                    str(pending.error.get("code", "remote_error")),
                    str(pending.error.get("message", "Plugin RPC request failed")),
                    pending.error.get("data"),
                )
            return pending.result
        finally:
            timer.stop()
            self._requests.cancel(request_id)
            self._pending.pop(request_id, None)

    def call_async(
        self, method: str, params: Any, finished: Callable[[Any, Exception | None], None],
        *, timeout_ms: int = 10_000,
    ) -> str:
        """Send without a nested Qt event loop. The caller owns the request ID."""
        if not 0 < timeout_ms <= 2_147_483_647:
            raise ValueError("Invalid RPC timeout")
        message = request_message(method, params)
        key = message["id"]
        self._requests.begin(key, timeout_ms)
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.timeout.connect(lambda: self._finish_async(key, None, TimeoutError(f"RPC timeout: {method}")))
        self._async[key] = timer, finished
        try:
            timer.start(timeout_ms)
            self.send(message)
        except (RuntimeError, OSError, TypeError, ValueError):
            self.cancel(key)
            raise
        return key

    def cancel(self, key: str) -> None:
        """Detach a pending UI receipt without replaying a mutating operation."""
        pending = self._async.pop(key, None)
        if pending is not None:
            self._requests.cancel(key)
            timer, _ = pending
            timer.stop()
            timer.deleteLater()

    def _finish_async(self, key: str, result: Any, error: Exception | None) -> None:
        pending = self._async.get(key)
        if pending is None:
            return
        _, finished = pending
        self.cancel(key)
        # Leave the socket callback before dialogs or rendering can run.
        QTimer.singleShot(0, lambda: finished(result, error))

    def _read_available(self) -> None:
        if self._disposed:
            return
        try:
            messages = self.decoder.feed(bytes(self.socket.readAll()))
            for message in messages:
                if self._disposed:
                    return
                self.message_received.emit(message)
                kind = message.get("kind")
                if kind == "response":
                    self._handle_response(message)
                elif kind == "request":
                    self._handle_request(message)
                else:
                    self._handle_event(message)
        except Exception as exc:
            if not self._disposed:
                self.protocol_failed.emit(str(exc))
                self.socket.abort()

    def _handle_response(self, message: dict[str, Any]) -> None:
        request_id = str(message.get("id", ""))
        if not self._requests.complete(request_id):
            return
        if request_id in self._async:
            error = message.get("error")
            self._finish_async(
                request_id, message.get("result"),
                RpcRemoteError(
                    str(error.get("code", "remote_error")), str(error.get("message", "Plugin RPC request failed")),
                    error.get("data"),
                ) if isinstance(error, dict) else None,
            )
            return
        pending = self._pending.get(request_id)
        if pending is None:
            return
        pending.result = message.get("result")
        pending.error = message.get("error") if isinstance(message.get("error"), dict) else None
        pending.finished = True
        pending.loop.quit()

    def _handle_request(self, message: dict[str, Any]) -> None:
        self.request_received.emit(message)
        request_id = str(message.get("id", ""))
        method = str(message.get("method", ""))
        handler = self.handlers.get(method)
        if handler is None:
            self.send(response_message(request_id, error={
                "code": "method_not_found",
                "message": f"Unknown RPC method: {method}",
            }))
            return
        try:
            result = handler(message.get("params"))
            self.send(response_message(request_id, result=result))
        except RpcRemoteError as exc:
            self.send(response_message(request_id, error={
                "code": exc.code,
                "message": str(exc),
                "data": exc.data,
            }))
        except Exception as exc:
            self.send(response_message(request_id, error={
                "code": "handler_error",
                "message": str(exc),
            }))

    def _handle_event(self, message: dict[str, Any]) -> None:
        self.event_received.emit(message)
        handler = self.handlers.get(str(message.get("method", "")))
        if handler is not None:
            handler(message.get("params"))

    def _on_disconnected(self) -> None:
        if self.socket.bytesAvailable():
            self._read_available()
        self._cancel_waiters()
        self.disconnected.emit()

    def _cancel_waiters(self) -> None:
        self._requests.disconnect()
        for pending in self._pending.values():
            if not pending.finished:
                pending.error = {"code": "disconnected", "message": "Plugin RPC peer disconnected"}
                pending.finished = True
                pending.loop.quit()
        for key in tuple(self._async):
            self._finish_async(key, None, RpcRemoteError("disconnected", "Plugin RPC peer disconnected"))


def connect_local_peer(
    server_name: str,
    *,
    timeout_ms: int = 5000,
    parent: QObject | None = None,
) -> RpcPeer:
    # A failed attempt must not leave a socket parented to a long-lived bridge.
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if not socket.waitForConnected(timeout_ms):
        raise ProtocolError(f"Could not connect to plugin RPC server: {socket.errorString()}")
    peer = RpcPeer(socket, parent)
    socket.setParent(peer)
    return peer
