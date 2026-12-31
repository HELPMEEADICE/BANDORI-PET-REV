"""Bounded, versioned client for the Rust owner's inherited private pipes.

Only the settings process owns this object. The reader never touches a widget.
Timeout, cancellation and disconnection complete a request exactly once.
"""
from concurrent.futures import Future, TimeoutError
import itertools
import json
import os
import queue
import threading
import time


class RuntimeErrorResponse(RuntimeError):
    pass


class RuntimeClient:
    MAX_FRAME = 2 * 1024 * 1024
    LIMIT = 64

    def __init__(self, output, notify, *, clock=time.time, event=None, disconnected=None):
        self._output = output
        self._notify = notify
        self._clock = clock
        self._event = event
        self._disconnected = disconnected
        self._outbox = queue.Queue(self.LIMIT + 1)
        self._ids = itertools.count(1)
        self._pending = {}
        self._lock = threading.Lock()
        self._closed = False
        self._stop_when_empty = threading.Event()
        self._writer = threading.Thread(target=self._write, name="Runtime API writer", daemon=True)
        self._writer.start()

    def start(self, fd=0):
        reader = threading.Thread(target=self._read, args=(os.dup(fd),), name="Runtime API reader", daemon=True)
        reader.start()

    def _read(self, fd):
        try:
            with os.fdopen(fd, "rb") as stream:
                while line := stream.readline(self.MAX_FRAME + 1):
                    if len(line) > self.MAX_FRAME:
                        break
                    self.receive(line.decode("utf-8").rstrip("\r\n"))
        except (OSError, UnicodeError, ValueError):
            pass
        finally:
            self._disconnect()

    def receive(self, line):
        kind, _, raw = line.partition("\t")
        if kind in ("SCREEN_SETTINGS_ACK", "SCREEN_STATUS"):
            self._notify(line)
        elif kind == "RUNTIME":
            envelope = json.loads(raw)
            if not isinstance(envelope, dict) or envelope.get("version") != 1:
                raise ValueError("invalid reply")
            if isinstance(envelope.get("event"), str):
                if envelope["event"] == "audio.started":
                    if type(envelope.get("id")) is not int:
                        raise ValueError("invalid audio event")
                    with self._lock:
                        entry = self._pending.get(envelope["id"])
                        if entry and entry[2] == "audio.test_speech" and entry[3] is not None:
                            entry[3].set()
                    return
                if self._event is not None:
                    self._event(envelope["event"], envelope.get("data"))
                return
            if type(envelope.get("id")) is not int or ("result" in envelope) == ("error" in envelope):
                raise ValueError("invalid reply")
            if "error" in envelope and not isinstance(envelope["error"], dict):
                raise ValueError("invalid error")
            with self._lock:
                entry = self._pending.pop(envelope["id"], None)
            if entry:
                future, _, _, _ = entry
                if future.set_running_or_notify_cancel():
                    if "result" in envelope:
                        future.set_result(envelope["result"])
                    else:
                        future.set_exception(RuntimeErrorResponse(envelope.get("error", {}).get("code", "unknown")))

    def _write(self):
        try:
            while (data := self._outbox.get()) is not None:
                self._output.write(data)
                self._output.flush()
                if self._stop_when_empty.is_set() and self._outbox.empty():
                    return
        except (OSError, ValueError):
            self._disconnect()

    def request(self, method, params=None, timeout=30, *, started=None):
        future = Future()
        with self._lock:
            if self._closed:
                raise ConnectionError("Runtime disconnected")
            if len(self._pending) >= self.LIMIT:
                raise RuntimeErrorResponse("busy")
            key = next(self._ids)
            frame = dict(version=1, id=key, method=method, params=params or {},
                         expires_ms=int((self._clock() + timeout) * 1000))
            data = b"RUNTIME\t" + json.dumps(frame, ensure_ascii=False, allow_nan=False,
                                              separators=(",", ":")).encode() + b"\n"
            if len(data) > self.MAX_FRAME:
                raise ValueError("request too large")
            try:
                self._outbox.put_nowait(data)
            except queue.Full as exc:
                raise RuntimeErrorResponse("busy") from exc
            self._pending[key] = future, time.monotonic() + timeout, method, started
        return key, future

    def send_command(self, command, body=""):
        """Handle Qt signals that can still fire while a dead owner is closing the window."""
        try:
            return self.request("settings.command", {"command": command, "body": body})
        except ConnectionError:
            # EOF is already queued on the Qt thread. In particular closeEvent
            # may emit EXIT as a result of that very EOF. Never replay it.
            return None
        except (RuntimeErrorResponse, ValueError):
            # A local refusal is definitive. Once admitted, only the owner's
            # receipt (or a query for that receipt) decides an Apply operation.
            if command == "SETTINGS":
                operation = json.loads(body).get("screen_settings_operation")
                if operation:
                    self._notify("SCREEN_SETTINGS_ACK\t" + json.dumps(
                        dict(operation=operation, accepted=False, reason="save_failed")))
                    return None
            raise

    def cancel(self, key, expired=False):
        with self._lock:
            entry = self._pending.pop(key, None)
        if entry:
            future, _, method, _ = entry
            if expired and future.set_running_or_notify_cancel():
                future.set_exception(TimeoutError("Runtime request expired"))
            elif not expired:
                future.cancel()
            if method == "runtime.cancel":
                return
            try:
                self.request("runtime.cancel", {"id": key}, timeout=2)
            except (ConnectionError, RuntimeErrorResponse):
                # Each request also carries a deadline enforced by the host.
                return

    def expire(self):
        now = time.monotonic()
        with self._lock:
            keys = [k for k, (_, deadline, _, _) in self._pending.items() if deadline <= now]
        for key in keys:
            self.cancel(key, expired=True)

    def worker_call(self, method, params, cancelled, timeout=30, *, on_started=None):
        """Blocking adapter exclusively for existing settings worker threads."""
        if threading.current_thread() is threading.main_thread():
            raise RuntimeError("Cannot block the Qt event loop")
        if cancelled():
            return None
        started = threading.Event() if on_started is not None else None
        key, future = self.request(method, params, timeout, started=started)
        end = time.monotonic() + timeout
        while not cancelled():
            try:
                return future.result(timeout=0.05)
            except TimeoutError:
                if future.done() or time.monotonic() >= end:
                    self.cancel(key)
                    raise
            finally:
                # Notify from this worker, never the pipe reader. Even a very
                # short clip can finish before our first 50 ms wait expires.
                if started is not None and started.is_set() and not cancelled():
                    started = None
                    on_started()
        self.cancel(key)
        return None

    def _disconnect(self, *, closing=False):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending, self._pending = self._pending, {}
        for future, _, _, _ in pending.values():
            if future.set_running_or_notify_cancel():
                future.set_exception(ConnectionError("Runtime disconnected"))
        if not closing:
            # A disconnected channel must never replay a pending paid request.
            while True:
                try:
                    self._outbox.get_nowait()
                except queue.Empty:
                    break
        self._stop_when_empty.set()
        try:
            self._outbox.put_nowait(None)
        except queue.Full:
            # The writer will drain the bounded tail and observe the stop flag.
            pass
        if not closing and self._disconnected is not None:
            self._disconnected()

    def close(self):
        self._disconnect(closing=True)
        if threading.current_thread() is not self._writer:
            self._writer.join(timeout=1)
