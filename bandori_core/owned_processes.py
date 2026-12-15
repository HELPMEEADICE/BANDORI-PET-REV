"""Lifetime of main's QProcesses, independent of which generation receives commands."""
import os
import sys
import threading
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QEventLoop, QObject, QProcess, QTimer, Slot

try:
    from bandori_core._pet_process import Lifecycle
except ImportError:
    Lifecycle = None  # Allow source checkouts without the extension.


def _read_stderr(process):
    data = bytes(process.readAllStandardError()).decode("utf-8", errors="replace").strip()
    if data:
        try:
            print(data)
        except UnicodeEncodeError:
            print(data.encode("ascii", errors="replace").decode("ascii"))


@dataclass
class _Child:
    finished: Callable
    stderr: Callable
    stdout: Callable | None
    request_stop: Callable | None
    retiring: bool = False
    reaping: bool = False


class OwnedProcesses(QObject):
    KILL_AFTER_MS = 800
    WATCHDOG_SECONDS = 1.5

    def __init__(self, parent=None):
        super().__init__(parent)
        self._children = {}
        self._lifecycle = Lifecycle() if Lifecycle is not None else None
        self.shutting_down = False
        self.forced_shutdown = False
        self._done = False
        self._watchdog = None
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self._check_drained)

    @classmethod
    def for_application(cls, app, request_shutdown):
        """Install before constructing services: external quit uses the normal drain."""
        owner = cls(app)
        app.aboutToQuit.connect(request_shutdown)
        app.aboutToQuit.connect(owner.wait_for_shutdown)
        return owner

    def start(self, process, finished, stderr=_read_stderr, stdout=None, *, request_stop=None):
        if self.shutting_down:
            raise RuntimeError("cannot launch an owned process during shutdown")
        if process in self._children:
            raise RuntimeError("process already owned")
        if self._lifecycle is not None and not self._lifecycle.register(id(process)):
            raise RuntimeError("cannot register owned process")
        self._children[process] = _Child(finished, stderr, stdout, request_stop)
        try:
            self._launch(process, stdout)
        except Exception:
            if process.state() == QProcess.ProcessState.NotRunning:
                self._reap(process)
            else:
                self.retire(process)
            raise

    def _launch(self, process, stdout):
        process.finished.connect(self._finished)
        process.errorOccurred.connect(self._error)
        process.readyReadStandardError.connect(self._stderr)
        if stdout is not None:
            process.readyReadStandardOutput.connect(self._stdout)
        process.start()

    @Slot()
    def _stderr(self):
        p = self.sender()
        if child := self._children.get(p):
            child.stderr(p)

    @Slot()
    def _stdout(self):
        p = self.sender()
        if child := self._children.get(p):
            child.stdout(p)

    @Slot(int, QProcess.ExitStatus)
    def _finished(self, _code, _status):
        self._reap(self.sender())

    @Slot(QProcess.ProcessError)
    def _error(self, error):
        # FailedToStart has no finished signal. Read/write/timeout errors are not exit receipts.
        if error == QProcess.ProcessError.FailedToStart:
            p = self.sender()
            print(f"Cannot start {p.program()}: {p.errorString()}", file=sys.stderr)
            self._reap(p)

    def _reap(self, p):
        child = self._children.get(p)
        if child is None or p.state() != QProcess.ProcessState.NotRunning:
            return
        if self._lifecycle is not None:
            if not self._lifecycle.begin_reap(id(p)):
                return
        elif child.reaping:
            return
        else:
            child.reaping = True
        try:
            child.stderr(p)
            if child.stdout is not None:
                child.stdout(p)
            child.finished(p)
        finally:
            if self._lifecycle is not None:
                self._lifecycle.release(id(p))
            del self._children[p]
            p.deleteLater()

    def retire(self, p):
        """Stop a replaced generation; never broadcast its stop to the replacement."""
        self._request_stop(p, terminate=True)

    def _request_stop(self, p, *, terminate):
        child = self._children.get(p)
        if child is None:
            return
        if p.state() == QProcess.ProcessState.NotRunning:
            self._reap(p)
            return
        should_stop = self._lifecycle.retire(id(p)) if self._lifecycle is not None else not child.retiring
        if should_stop:
            child.retiring = True
            QTimer.singleShot(self.KILL_AFTER_MS, p, lambda: self._kill_if_running(p))
            if child.request_stop is not None:
                child.request_stop()
            elif terminate:
                p.terminate()

    def _kill_if_running(self, p):
        if p in self._children and p.state() != QProcess.ProcessState.NotRunning:
            if self._lifecycle is not None and not self._lifecycle.escalate(id(p)):
                return
            print(f"Forcing owned child to exit: {p.program()} (pid={p.processId()})", file=sys.stderr)
            if self._lifecycle is not None:
                self.forced_shutdown = self._lifecycle.forced
            elif self.shutting_down:
                self.forced_shutdown = True
            p.kill()  # Still owned until the OS exit and final output have been observed.

    @staticmethod
    def _hard_exit():
        try:
            os.write(2, b"Main shutdown did not drain before its deadline; forcing exit.\n")
        finally:
            os._exit(1)

    def shutdown(self, notify, stop_workers, workers_busy, on_drained):
        if self._lifecycle is not None:
            if not self._lifecycle.shutdown():
                return
        elif self.shutting_down:
            return
        self.shutting_down = True
        self._workers_busy = workers_busy
        self._on_drained = on_drained
        self._watchdog = threading.Timer(self.WATCHDOG_SECONDS, self._hard_exit)
        self._watchdog.daemon = True
        self._watchdog.start()
        notify()
        for p in tuple(self._children):
            self._request_stop(p, terminate=False)  # Allow the SHUTDOWN IPC to actually run.
        stop_workers()
        self._poll.start()

    @Slot()
    def _check_drained(self):
        if self._children or self._done:
            return
        busy = bool(self._workers_busy())
        drained_now = self._lifecycle.drain(busy) if self._lifecycle is not None else not busy
        if drained_now:
            self._poll.stop()
            self._done = True
            drained, self._on_drained = self._on_drained, None
            drained()

    def wait_for_shutdown(self):
        """An external Qt quit may bypass the tray. Keep delivering IO and exit signals."""
        if not self._done:
            loop = QEventLoop()
            self._on_drained = loop.quit
            loop.exec()
            if not self._done:
                self._hard_exit()

    def exit_code(self, qt_code):
        # Called only after app.exec() returns, including the aboutToQuit cleanup handlers.
        self._watchdog.cancel()
        return qt_code or int(self.forced_shutdown)
