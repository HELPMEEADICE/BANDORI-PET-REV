"""Exercise model storage and the private settings pipe without a microphone or network."""
import hashlib
import io
import json
import os
import sys
import threading
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QProcess
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QWidget

from bandori_audio import asr_manager as asr
from bandori_core import native_chat
from bandori_core.data_package import DATA_CATEGORY_ASR, DATA_CONFIG_KEYS, import_fields
from bandori_core.runtime_client import RuntimeClient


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


@pytest.mark.parametrize("control,device,microphone", [
    ("stop", "auto", "default"), ("stop", "cpu", "default"), ("cancel", "auto", "default"),
    ("stop", "vulkan:10de:001b:0000:01:00.0", "mic:usb-01"), ("stop", "auto", "mic:headset"),
])
def test_private_pipes_forward_only_recognition_options_and_wait_for_exit(monkeypatch, control, device, microphone):
    # Exercise the actual QProcess pipe framing, including a late result during
    # cancellation. No model or desktop runtime is required by this fixture.
    script = """
import sys, json
assert sys.argv[1:3] == ['--asr-test','--stdio']
assert json.loads(input()) == {'asr_language':'ja','asr_streaming':True,'asr_max_record_seconds':10,
                              'asr_device':sys.argv[-3], 'asr_microphone':sys.argv[-2]}
print(json.dumps({'kind':'device','text':'CPU · FP32'}))
print(json.dumps({'kind':'recording'}))
print(json.dumps({'kind':'partial','text':'声'}))
assert input() == sys.argv[-1]
print(json.dumps({'kind':'transcribing'}))
print(json.dumps({'kind':'final','text':'音声'}))
"""

    class TestPipe(QProcess):
        def start(self, program, args):
            assert args[2:4] == ["--assets-root", str(asr.app_base_dir())]
            super().start(sys.executable, ["-u", "-c", script, *args, device, microphone, control])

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
    if microphone != "default":
        session.start("ja", True, 10, device, microphone)
    elif device == "auto":
        session.start("ja", True, 10)
    else:
        session.start("ja", True, 10, device)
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


def device_pipe(monkeypatch, script, query_type=asr.ASRDeviceQuery):
    """A stand-in for the native executable, with the real Qt process and private pipes."""
    expected_args = ["--asr-devices", "--stdio"]
    if query_type is asr.ASRMicrophoneQuery:
        expected_args = ["--asr-microphones", "--stdio", "--assets-root", str(asr.app_base_dir())]
    script = f"""
import os, sys, time
assert sys.argv[1:] == {expected_args!r}
assert 'BANDORI_PLUGIN_COMPONENT_TOKEN' not in os.environ
assert sys.stdin.buffer.read() == b''
""" + script

    class DevicePipe(QProcess):
        def start(self, program, args):
            super().start(program, ["-u", "-c", script, *args])

    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "private")
    monkeypatch.setattr(asr, "QProcess", DevicePipe)
    monkeypatch.setattr(native_chat, "executable", lambda _: sys.executable)
    query = query_type()
    events = []
    query.devices.connect(events.append)
    query.error.connect(events.append)
    query.finished.connect(lambda: events.append("finished"))
    return query, events


@pytest.mark.parametrize("query_type,devices", [
    (asr.ASRDeviceQuery, []),
    (asr.ASRDeviceQuery, [("vulkan:10de:001b:", "显卡 A"), ("vulkan:10de:001b:#2", "GPU B")]),
    (asr.ASRMicrophoneQuery, []),
    (asr.ASRMicrophoneQuery, [("mic:usb-01", "USB 麦克风"), ("mic:headset", "Headset")]),
])
def test_query_returns_only_the_native_device_list(monkeypatch, tmp_path, query_type, devices):
    assets = tmp_path / "应用 assets"
    assets.mkdir()
    monkeypatch.setattr(asr, "app_base_dir", lambda: assets)
    data = {"devices": [{"id": key, "name": name} for key, name in devices]}
    payload = (json.dumps(data, ensure_ascii=False) + "\n").encode()
    query, events = device_pipe(monkeypatch, f"sys.stdout.buffer.write({payload!r})", query_type)
    query.start()
    assert query.wait(5000)
    assert not query.isRunning()
    assert events == [devices, "finished"]


@pytest.mark.parametrize("payload", [
    b"\xff", b"{}", b'{"devices":{}}', b'{"devices":[null]}', b'{"devices":[]}\n{}',
    b'{"devices":[{"id":"cpu","name":"unexpected"}]}',
    b'{"devices":[{"id":"vulkan:0","name":"A"},{"id":"vulkan:0","name":"B"}]}',
])
def test_query_rejects_malformed_responses(monkeypatch, payload):
    query, events = device_pipe(monkeypatch, f"sys.stdout.buffer.write({payload!r})")
    query.start()
    assert query.wait(5000)
    assert events == ["SenseVKoice: invalid device list", "finished"]


@pytest.mark.parametrize("key", ["mic:", "default", "vulkan:gpu"])
def test_microphone_inventory_rejects_invalid_ids(monkeypatch, key):
    payload = json.dumps({"devices": [{"id": key, "name": "Microphone"}]})
    query, events = device_pipe(monkeypatch, f"print({payload!r})", asr.ASRMicrophoneQuery)
    query.start()
    assert query.wait(5000)
    assert events == ["SenseVKoice: invalid device list", "finished"]


def test_query_checks_exit_status_before_delivering_results(monkeypatch):
    query, events = device_pipe(monkeypatch, """print('{"devices":[]}')
sys.exit('Vulkan loader failed')
""")
    query.start()
    assert query.wait(5000)
    assert events == ["Vulkan loader failed", "finished"]


def test_query_failed_start_finishes_once(monkeypatch, tmp_path):
    monkeypatch.setattr(native_chat, "executable", lambda _: tmp_path / "missing-chat")
    query = asr.ASRDeviceQuery()
    events = []
    query.error.connect(events.append)
    query.finished.connect(lambda: events.append("finished"))
    query.start()
    assert query.wait(5000)
    assert len(events) == 2 and events[0] and events[1] == "finished"
    assert not query.isRunning() and not query._timer.isActive()


def test_query_cancel_suppresses_late_results(monkeypatch):
    query, events = device_pipe(monkeypatch, "time.sleep(10)")
    query.start()
    assert query.isRunning()
    query.cancel()
    query.cancel()
    assert query.wait(5000)
    assert events == ["finished"]


def test_unexpected_device_probe_death_reports_one_error(monkeypatch):
    query, events = device_pipe(monkeypatch, "time.sleep(10)")
    query.start()
    assert query._process.waitForStarted(5000)
    query._process.kill()
    assert query.wait(5000)
    assert len(events) == 2 and events[0] and events[1] == "finished"


def test_query_timeout_stops_the_driver_probe(monkeypatch):
    query, events = device_pipe(monkeypatch, "time.sleep(10)")
    finished = QSignalSpy(query.finished)
    query.start()
    query._timer.start(10)
    assert finished.wait(5000)
    assert not query.isRunning()
    assert events == ["SenseVKoice: timeout", "finished"]


@pytest.fixture
def managed_query(monkeypatch):
    monkeypatch.setattr(native_chat, "executable", lambda _: pytest.fail("unexpected offline probe"))
    window = QWidget()
    combo = QWidget(window)
    client = window._runtime_client = RuntimeClient(io.BytesIO(), lambda _: None)
    query = asr.ASRMicrophoneQuery(combo)
    events = []
    query.devices.connect(events.append)
    query.error.connect(events.append)
    query.finished.connect(lambda: events.append("finished"))
    try:
        yield client, query, events
    finally:
        client.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def reply_in_reader(client, key, **response):
    line = "RUNTIME\t" + json.dumps(dict(version=1, id=key, **response))
    reader = threading.Thread(target=client.receive, args=(line,))
    reader.start()
    reader.join(timeout=2)
    assert not reader.is_alive()


@pytest.mark.parametrize("response,expected", [
    ({"result": [{"id": "mic:0", "name": "设备 1"}]}, [("mic:0", "设备 1")]),
    ({"result": []}, []),
    ({"result": [{"id": "mic:", "name": "声卡"}]}, "SenseVKoice: invalid device list"),
    ({"result": [{"id": "mic:1", "name": "A"}, {"id": "mic:1", "name": "B"}]},
     "SenseVKoice: invalid device list"),
    ({"error": {"code": "audio_unavailable"}}, "audio_unavailable"),
])
def test_managed_probe_uses_owner_and_validates_reply_on_ui_thread(application, managed_query, response, expected):
    client, query, events = managed_query
    query.start()
    query.start()
    assert [item[2] for item in client._pending.values()] == ["audio.list_devices"]
    reply_in_reader(client, 1, **response)
    assert not events and query.isRunning()
    application.processEvents()
    assert events == [expected, "finished"]
    assert not query.isRunning() and query.wait(0)
    assert not query._timer.isActive()


def test_managed_cancel_ignores_already_queued_reply_after_restart(application, managed_query):
    client, query, events = managed_query
    query.start()
    reply_in_reader(client, 1, result=[{"id": "mic:1", "name": "late"}])
    query.cancel()
    query.cancel()
    assert query.wait(0)
    query.start()
    reply_in_reader(client, 2, result=[])
    application.processEvents()
    assert events == ["finished", [], "finished"]


def test_managed_timeout_requests_owner_cancellation_exactly_once(application, managed_query):
    client, query, events = managed_query
    query.start()
    query._timeout()
    query.cancel()
    assert [item[2] for item in client._pending.values()] == ["runtime.cancel"]
    reply_in_reader(client, 1, result=[])
    application.processEvents()
    assert events == ["SenseVKoice: timeout", "finished"]


def test_managed_disconnect_and_closed_client_do_not_start_private_probe(application, managed_query):
    client, query, events = managed_query
    query.start()
    client.close()
    application.processEvents()
    query.start()
    assert events == ["Runtime disconnected", "finished"] * 2
    assert not query.isRunning()


def test_managed_destroyed_widget_drops_result_and_releases_ticket(application, managed_query):
    client, query, events = managed_query
    query.start()
    query.parent().deleteLater()
    application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert [item[2] for item in client._pending.values()] == ["runtime.cancel"]
    reply_in_reader(client, 1, result=[])
    application.processEvents()
    assert not events
