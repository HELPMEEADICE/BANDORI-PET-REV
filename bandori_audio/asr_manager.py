"""Verified SenseVoice downloads and private pipes for chat's ASR device list and microphone test."""
import hashlib
import json
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QProcess, Qt, QThread, QTimer, Signal, Slot

from bandori_core.process_utils import app_base_dir, app_data_dir, app_runtime_dir

# SenseVKoice/tools/download.py at 1e6d07f. The optional packed FP16 copy
# is not required. The same FP32 weights support both CPU and Vulkan.
_MODEL_URL = (
    "https://www.modelscope.cn/models/HELPMEEADICE/SenseVoiceSmall-SenseVKoice-Safetensors/"
    "resolve/0a78ef93fa6ef0ddda0824af23eb1fb9f57671b1/"
)
_FILES = {
    "am.mvn": (11203, "29b3c740a2c0cfc6b308126d31d7f265fa2be74f3bb095cd2f143ea970896ae5"),
    "tokens.txt": (315894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
    "model.safetensors": (936100028, "eac95ea42c70c90b477838daa814ba7db01581eab3fffcb1c7cc610ec4202269"),
}
_CHUNK = 256 * 1024


def _model_dir() -> Path:
    return app_runtime_dir(create=False) / "asr" / "sensevoice-small"


def last_device() -> str:
    """The last verified inference backend, never a guess from adapter inventory."""
    try:
        with (_model_dir() / "last-device.txt").open(encoding="utf-8") as stream:
            return stream.read(512).strip()
    except (OSError, UnicodeError):
        return ""


def model_ready() -> bool:
    """Quick status for the Qt thread. Only publish a file after checking its hash."""
    directory = _model_dir()
    try:
        return all((directory / name).is_file() and (directory / name).stat().st_size == size
                   for name, (size, _) in _FILES.items())
    except OSError:
        return False


class _Cancelled(Exception):
    pass


class ASRDownloadWorker(QThread):
    progress = Signal(int)
    error = Signal(str)
    succeeded = Signal()
    cancelled = Signal()

    def cancel(self):
        self.requestInterruption()

    def _check(self):
        if self.isInterruptionRequested():
            raise _Cancelled

    def _digest(self, path):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while block := source.read(_CHUNK):
                self._check()
                digest.update(block)
        return digest

    def _fetch(self, path, size, expected, report):
        import requests

        self._check()
        if path.is_file() and path.stat().st_size == size and self._digest(path).hexdigest() == expected:
            return
        # Retain partial data across cancellation and network failures. Rehash
        # it on resume, including when a CDN ignores the Range header.
        part = path.with_suffix(path.suffix + ".part")
        if part.is_symlink():
            raise OSError(f"Invalid download path: {part.name}")
        offset = part.stat().st_size if part.is_file() else 0
        if offset >= size:
            offset = 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        with requests.get(_MODEL_URL + path.name, headers=headers, stream=True, timeout=(8, 15)) as response:
            response.raise_for_status()
            if not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                if response.status_code != 200 or "Content-Range" in response.headers:
                    raise OSError(f"Invalid download range: {path.name}")
                offset = 0
            digest = self._digest(part) if offset else hashlib.sha256()
            with part.open("ab" if offset else "wb") as target:
                for block in response.iter_content(_CHUNK):
                    self._check()
                    offset += len(block)
                    if offset > size:
                        raise OSError(f"Unexpected download size: {path.name}")
                    target.write(block)
                    digest.update(block)
                    report(offset)
        self._check()
        if offset != size:
            raise OSError(f"Incomplete download: {path.name} ({offset}/{size})")
        if digest.hexdigest() != expected:
            part.unlink(missing_ok=True)
            raise OSError(f"SHA-256 mismatch: {path.name}")
        part.replace(path)

    def run(self):
        directory = _model_dir()
        total = sum(size for size, _ in _FILES.values())
        completed = 0
        last = -1

        def report(offset):
            nonlocal last
            percent = min(99, (completed + offset) * 100 // total)
            if percent != last:
                last = percent
                self.progress.emit(percent)

        try:
            directory.mkdir(parents=True, exist_ok=True)
            lock = QLockFile(str(directory / "download.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise OSError("Another download is active or the model directory is not writable.")
            try:
                report(0)
                for name, (size, expected) in _FILES.items():
                    self._fetch(directory / name, size, expected, report)
                    completed += size
                    report(0)
                self._check()
            finally:
                lock.unlock()
        except _Cancelled:
            self.cancelled.emit()
        except Exception as exc:
            if self.isInterruptionRequested():
                self.cancelled.emit()
            else:
                self.error.emit(str(exc))
        else:
            self.progress.emit(100)
            self.succeeded.emit()


class _ASRPipe(QObject):
    """One native chat command at a time. Only publish results after a clean exit."""
    error = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._process = QProcess(self)
        self._process.errorOccurred.connect(self._process_error)
        self._process.finished.connect(self._finish)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timeout)
        self._running = False
        self._cancelled = False
        self._result = None
        self._failure = None

    def _start(self, command, timeout_ms, options=None):
        from bandori_core.native_chat import child_environment, executable

        if self._running:
            return
        self._running = True
        self._cancelled = False
        self._result = self._failure = None
        try:
            base = app_base_dir()
            binary = executable(base)
            self._process.setWorkingDirectory(str(base))
            self._process.setProcessEnvironment(child_environment())
            args = [command, "--stdio"]
            # Both microphone commands resolve the packaged PortAudio library.
            if options is not None or command == "--asr-microphones":
                args.extend(["--assets-root", str(base)])
            if options is not None:
                args.extend(["--root", str(app_data_dir())])
                payload = (json.dumps(options) + "\n").encode()
            self._timer.start(timeout_ms)
            self._process.start(str(binary), args)
            # FailedToStart may arrive synchronously, especially on Windows.
            if self._running:
                if options is None:
                    self._process.closeWriteChannel()
                else:
                    self._process.write(payload)
        except (OSError, ValueError, RuntimeError, TypeError, OverflowError) as exc:
            self._failure = str(exc)
            if self._process.state() == QProcess.ProcessState.NotRunning:
                self._finish()
            else:
                self._process.kill()

    def isRunning(self):
        return self._running

    def wait(self, ms):
        if self._running:
            self._process.waitForFinished(ms)
        return not self._running

    def _timeout(self):
        if not self._cancelled:
            self._failure = "SenseVKoice: timeout"
        self._process.kill()

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._failure = self._process.errorString()
            self._finish()

    def _finish(self, code=0, status=QProcess.ExitStatus.NormalExit):
        if not self._running:
            return
        self._timer.stop()
        self._running = False
        self._report(code, status)
        self.finished.emit()

    def _exit_error(self, code):
        stderr = bytes(self._process.readAllStandardError()).decode("utf-8", errors="replace")
        return stderr[-500:].strip() or f"SenseVKoice: chat exited without a result ({code})"


class ASRDeviceQuery(_ASRPipe):
    """Ask the native Vulkan loader for the GPU choices. No model or microphone needed."""
    devices = Signal(list)
    _command = "--asr-devices"
    _prefix = "vulkan:"

    def start(self):
        self._start(self._command, 15_000)

    def cancel(self):
        if self._running and not self._cancelled:
            self._cancelled = True
            self._process.kill()

    def _report(self, code, status):
        if self._cancelled:
            return
        if self._failure or code or status != QProcess.ExitStatus.NormalExit:
            self.error.emit(self._failure or self._exit_error(code))
            return
        try:
            data = bytes(self._process.readAllStandardOutput()).decode("utf-8")
            items = json.loads(data)["devices"]
        except (ValueError, TypeError, KeyError, RecursionError):
            self.error.emit("SenseVKoice: invalid device list")
        else:
            self._publish(items)

    def _publish(self, items):
        try:
            if not isinstance(items, list):
                raise ValueError
            devices = []
            seen = set()
            for item in items:
                key, name = item["id"], item["name"]
                if not isinstance(key, str) or not key.startswith(self._prefix) or not key.partition(":")[2].strip():
                    raise ValueError
                if key in seen or not isinstance(name, str) or not name.strip():
                    raise ValueError
                seen.add(key)
                devices.append((key, name))
        except (ValueError, TypeError, KeyError, RecursionError):
            self.error.emit("SenseVKoice: invalid device list")
        else:
            self.devices.emit(devices)


class _DeviceReply(QObject):
    """A reader callback can outlive the combo box. Only Qt invokes its receiver."""
    ready = Signal(object)

    def __init__(self, client):
        super().__init__()
        self.client = client
        self.key = None

    def forward(self, future):
        self.ready.emit(future)

    @Slot()
    def cancel(self):
        key, self.key = self.key, None
        if key is not None:
            self.client.cancel(key)


class ASRMicrophoneQuery(ASRDeviceQuery):
    """Use the running owner's PortAudio inventory or the offline native pipe."""
    _command = "--asr-microphones"
    _prefix = "mic:"

    def __init__(self, parent=None):
        super().__init__(parent)
        window = parent.window() if hasattr(parent, "window") else parent
        client = getattr(window, "_runtime_client", None)
        self._reply = None
        if client is not None:
            self._reply = _DeviceReply(client)
            self._reply.ready.connect(self._received, Qt.ConnectionType.QueuedConnection)
            self.destroyed.connect(self._reply.cancel)

    def start(self):
        if self._reply is None:
            return super().start()
        if self._running:
            return
        self._running = True
        try:
            self._reply.key, self._result = self._reply.client.request("audio.list_devices", timeout=15)
        except (ConnectionError, RuntimeError, ValueError) as exc:
            self._complete(error=str(exc))
            return
        self._timer.start(15_000)
        self._result.add_done_callback(self._reply.forward)

    @Slot(object)
    def _received(self, future):
        if future is not self._result:
            return
        self._reply.key = None
        if future.cancelled():
            self._complete(cancelled=True)
            return
        try:
            items = future.result()
        except TimeoutError:
            self._complete(error="SenseVKoice: timeout")
        except (ConnectionError, RuntimeError) as exc:
            self._complete(error=str(exc))
        else:
            self._complete(items)

    def _complete(self, items=None, *, error=None, cancelled=False):
        if not self._running:
            return
        self._timer.stop()
        self._running = False
        self._result = None
        self._reply.cancel()
        if error is not None:
            self.error.emit(error)
        elif not cancelled:
            self._publish(items)
        self.finished.emit()

    def cancel(self):
        if self._reply is None:
            return super().cancel()
        self._complete(cancelled=True)

    def _timeout(self):
        if self._reply is None:
            return super()._timeout()
        self._complete(error="SenseVKoice: timeout")

    def wait(self, ms):
        return super().wait(ms) if self._reply is None else not self._running


class ASRTestSession(_ASRPipe):
    """Run chat's microphone path without a chat window or a conversation."""
    device = Signal(str)
    recording = Signal()
    transcribing = Signal()
    partial = Signal(str)
    transcribed = Signal(str)
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._process.readyReadStandardOutput.connect(self._read)

    def start(self, language: str, streaming: bool, max_seconds: int, device: str = "auto",
              microphone: str = "default"):
        self._start("--asr-test", (max_seconds + 180) * 1000, {
            "asr_language": language, "asr_streaming": streaming,
            "asr_max_record_seconds": max_seconds, "asr_device": device, "asr_microphone": microphone,
        })

    def stop(self):
        if self._running and not self._cancelled:
            self._process.write(b"stop\n")

    def cancel(self):
        if self._running and not self._cancelled:
            self._cancelled = True
            self._process.write(b"cancel\n")
            self._process.closeWriteChannel()
            self._timer.start(1500)

    def _read(self):
        process = self._process
        while process.canReadLine():
            line = bytes(process.readLine())
            if self._cancelled or self._failure:
                continue
            try:
                frame = json.loads(line)
                kind = frame["kind"]
                text = frame.get("text")
                if kind == "recording":
                    self.recording.emit()
                elif kind == "transcribing":
                    self.transcribing.emit()
                elif kind == "cancelled":
                    self._cancelled = True
                elif not isinstance(text, str):
                    raise ValueError
                elif kind == "device":
                    self.device.emit(text)
                elif kind == "partial":
                    self.partial.emit(text)
                elif kind == "final":
                    self._result = text
                elif kind == "error":
                    self._failure = text
                else:
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                self._failure = "SenseVKoice: invalid chat response"
                process.kill()

    def _report(self, code, status):
        self._read()
        if self._cancelled:
            self.cancelled.emit()
        elif self._failure:
            self.error.emit(self._failure)
        elif code or status != QProcess.ExitStatus.NormalExit or not self._result:
            self.error.emit(self._exit_error(code))
        else:
            self.transcribed.emit(self._result)
