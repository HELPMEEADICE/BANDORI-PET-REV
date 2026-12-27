"""Exercise model storage and the private settings pipe without a microphone or network."""
import hashlib
import os
import sys
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

from bandori_audio import asr_manager as asr
from bandori_core import native_chat
from bandori_core.data_package import DATA_CATEGORY_ASR, DATA_CONFIG_KEYS, import_fields


@pytest.fixture(scope="module", autouse=True)
def application():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def model(tmp_path, monkeypatch):
    path = tmp_path / "model.safetensors"
    monkeypatch.setattr(asr, "_model_dir", lambda: tmp_path)
    monkeypatch.setattr(asr, "_FILES", {path.name: (6, hashlib.sha256(b"abcdef").hexdigest())})
    return path


class Download:
    def __init__(self, *chunks, offset=None):
        self.chunks = chunks
        self.status_code = 200 if offset is None else 206
        self.headers = {} if offset is None else {"Content-Range": f"bytes {offset}-5/6"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield from self.chunks


def run_download():
    worker = asr.ASRDownloadWorker()
    events = []
    worker.progress.connect(events.append)
    worker.error.connect(events.append)
    worker.succeeded.connect(lambda: events.append("done"))
    worker.cancelled.connect(lambda: events.append("cancelled"))
    worker.run()
    return events


def test_resume_and_skip_verified_files(model, monkeypatch):
    model.with_suffix(".safetensors.part").write_bytes(b"abc")
    get = Mock(return_value=Download(b"def", offset=3))
    monkeypatch.setattr("requests.get", get)
    assert not asr.model_ready()
    assert run_download()[-2:] == [100, "done"]
    assert get.call_args.kwargs["headers"] == {"Range": "bytes=3-"}
    assert get.call_args.args[0] == asr._MODEL_URL + model.name
    assert model.read_bytes() == b"abcdef" and asr.model_ready()
    assert run_download()[-1] == "done"
    assert get.call_count == 1


def test_ignored_range_restarts_and_bad_checksum_never_publishes(model, monkeypatch):
    partial = model.with_suffix(".safetensors.part")
    partial.write_bytes(b"abc")
    model.write_bytes(b"old")
    get = Mock(side_effect=[Download(b"badbad"), Download(b"abc", b"def")])
    monkeypatch.setattr("requests.get", get)
    assert "SHA-256" in run_download()[-1]
    assert model.read_bytes() == b"old" and not partial.exists()
    assert run_download()[-1] == "done"
    assert model.read_bytes() == b"abcdef"


def test_cancellation_keeps_only_partial_file(model, monkeypatch):
    monkeypatch.setattr("requests.get", Mock(return_value=Download(b"abc", b"def")))
    check = Mock(side_effect=[False, False, True])
    monkeypatch.setattr(asr.ASRDownloadWorker, "isInterruptionRequested", check)
    assert run_download()[-1] == "cancelled"
    assert not model.exists()
    assert model.with_suffix(".safetensors.part").read_bytes() == b"abc"


def test_last_device_is_optional(model):
    assert asr.last_device() == ""
    (model.parent / "last-device.txt").write_text("Vulkan · GPU · FP32\n", encoding="utf-8")
    assert asr.last_device() == "Vulkan · GPU · FP32"


def test_import_ignores_retired_endpoints_and_credentials():
    old = {"asr_api_url": "https://example.invalid", "asr_api_key": "old",
           "asr_model_id": "other", "asr_language": "yue", "asr_streaming": False}
    assert import_fields(old, DATA_CONFIG_KEYS[DATA_CATEGORY_ASR]) == {"asr_language": "yue", "asr_streaming": False}


@pytest.mark.parametrize("control", ["stop", "cancel"])
def test_private_pipes_forward_only_recognition_options_and_wait_for_exit(monkeypatch, control):
    # Exercise the actual QProcess pipe framing, including a late result during
    # cancellation. No model or desktop runtime is required by this fixture.
    script = """
import sys, json
assert sys.argv[1:3] == ['--asr-test','--stdio']
assert json.loads(input()) == {'asr_language':'ja','asr_streaming':True,'asr_max_record_seconds':10}
print(json.dumps({'kind':'device','text':'CPU · FP32'}))
print(json.dumps({'kind':'recording'}))
print(json.dumps({'kind':'partial','text':'声'}))
assert input() == sys.argv[-1]
print(json.dumps({'kind':'transcribing'}))
print(json.dumps({'kind':'final','text':'音声'}))
"""

    class TestPipe(QProcess):
        def start(self, program, args):
            super().start(sys.executable, ["-u", "-c", script, *args, control])

    monkeypatch.setattr(asr, "QProcess", TestPipe)
    monkeypatch.setattr(native_chat, "executable", lambda _: sys.executable)
    events = []
    session = asr.ASRTestSession()
    session.device.connect(events.append)
    session.partial.connect(events.append)
    session.transcribed.connect(events.append)
    session.error.connect(events.append)
    session.cancelled.connect(lambda: events.append("cancelled"))
    session.finished.connect(lambda: events.append("finished"))
    session.start("ja", True, 10)
    getattr(session, control)()
    assert session.wait(10000)
    assert events == (["CPU · FP32", "声", "音声", "finished"] if control == "stop" else ["cancelled", "finished"])
    assert not session.isRunning()


def test_missing_chat_reports_one_error_and_finishes(monkeypatch):
    monkeypatch.setattr(native_chat, "executable", Mock(side_effect=FileNotFoundError("missing chat")))
    session = asr.ASRTestSession()
    events = []
    session.error.connect(events.append)
    session.finished.connect(lambda: events.append("finished"))
    session.start("auto", True, 60)
    assert events == ["missing chat", "finished"]
    assert not session.isRunning()
