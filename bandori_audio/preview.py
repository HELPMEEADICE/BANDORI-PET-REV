"""Qt preview controls. The Rust speech engine owns requests, decoding and playback."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
import subprocess
import threading

from PySide6.QtCore import QThread, Signal

from bandori_core.host_program import host_program
from bandori_core.process_utils import app_base_dir
from bandori_core.runtime_client import RuntimeClient, RuntimeErrorResponse


@contextmanager
def _offline(root):
    # No credential or test text belongs on the command line or in a file.
    # The helper exits on EOF and cannot activate the application.
    with subprocess.Popen(
        [host_program(root), "--test-speech", root], cwd=root, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        runtime = RuntimeClient(proc.stdin, lambda _: None)
        try:
            runtime.start(proc.stdout.fileno())
            yield runtime
        finally:
            runtime.close()
            try:
                proc.stdin.close()
            except BrokenPipeError:
                # A one-shot process may have exited before cancellation.
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


class SpeechPreview(QThread):
    playing = Signal()
    error = Signal(str)

    def __init__(self, text, character, config, parent):
        super().__init__(parent)
        self._runtime = getattr(parent, "_runtime_client", None)
        self._cancel = threading.Event()
        profile = {k: v for k, v in config.items() if k not in ("tts_enabled", "tts_qwen_settings")}
        self._params = dict(text=text, character=character, config=profile)

    def cancel(self):
        self._cancel.set()
        self.requestInterruption()

    def cancelled(self):
        return self._cancel.is_set() or self.isInterruptionRequested()

    def _preview(self, runtime):
        runtime.worker_call("audio.test_speech", self._params, self.cancelled,
                            timeout=120, on_started=self.playing.emit)

    def run(self):
        try:
            if self.cancelled():
                return
            if self._runtime is not None:
                self._preview(self._runtime)
            else:
                with _offline(app_base_dir()) as runtime:
                    self._preview(runtime)
        except RuntimeErrorResponse as exc:
            if not self.cancelled():
                self.error.emit(str(exc))
        except (CancelledError, OSError, ValueError, subprocess.SubprocessError):
            if not self.cancelled():
                self.error.emit("audio_unavailable")
        finally:
            self._params.clear()
