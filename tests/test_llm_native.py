"""Loopback lifecycle and Qt integration tests. No model credentials required."""
import gc
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bandori_core import _pet_llm
from tests.native_llm import stream_events


@pytest.fixture
def endpoint():
    started = threading.Event()
    disconnected = threading.Event()
    counts = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            counts.append("GET")
            self.send_response(429 if len(counts) == 1 else 200)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = body["model"]
            counts.append(model)
            if model == "redirect":
                self.send_response(307)
                self.send_header("Location", "/must-not-replay")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if model == "midstream":
                self.send_response(200)
                self.send_header("Content-Length", "1000000")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n')
            if model in ("stall", "midstream"):
                self.close_connection = True
                started.set()
                self.connection.settimeout(4)
                try:
                    if not self.connection.recv(1):
                        disconnected.set()
                except ConnectionResetError:
                    disconnected.set()
                return
            if model == "plain":
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                data = json.dumps({"object": "response", "output_text": "plain", "id": "json"}, indent=2).encode()
            elif model == "oversize":
                self.send_response(200)
                data = b"data: " + b"x" * (4 * 1024 * 1024)
            elif model == "reject":
                self.send_response(429)
                data = b'{"error":{"message":"dummy-secret"}}'
            else:
                self.send_response(200)
                assert self.headers.get("Authorization") == "Bearer " + model
                delta = {"choices": [{"delta": {"content": model}, "finish_reason": "stop"}]}
                data = f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n".encode()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", counts, started, disconnected
        finally:
            http.shutdown()
            thread.join()


def stream(url, name, key=None):
    return _pet_llm.start(url, {"Authorization": "Bearer " + (key or name)}, {"stream": True, "model": name}, 5)


def test_isolation_and_configuration(endpoint):
    assert _pet_llm.BACKEND == "rust-pet-llm"
    url, counts, *_ = endpoint

    def generate(i):
        name = f"model-{i}"
        events = list(stream_events(stream(url, name)))
        assert events[-1][0] == "finished" and events[-1][1]["finish_reason"] == "stop"
        return "".join(text for kind, batch in events if kind == "delta" for text, _ in batch)

    with ThreadPoolExecutor(5) as pool:
        assert list(pool.map(generate, range(10))) == [f"model-{i}" for i in range(10)]
    assert len(counts) == 10


def test_get_retry_but_no_generation_retry_or_echo(endpoint):
    url, counts, *_ = endpoint
    assert _pet_llm.start(url, {}, None, 3).receive() == ("json", {})
    request = stream(url, "reject", key="dummy-secret")
    kind, (status, hint) = request.receive()
    assert kind == "http" and status == 429 and "dummy-secret" not in hint
    assert counts == ["GET", "GET", "reject"]


def test_drop_releases_stalled_request(endpoint):
    url, _, started, disconnected = endpoint
    handle = _pet_llm.start(url, {}, {"model": "stall"}, 5)
    assert started.wait(3)
    del handle
    gc.collect()
    assert disconnected.wait(2)


def test_offline_profile_probe_cancels_before_dispatch_and_drops_stalled_socket(endpoint):
    url, counts, started, disconnected = endpoint
    cfg = {"api_url": url, "api_key": "private", "model_id": "stall"}
    unopened = _pet_llm.ProfileProbe(cfg, False)
    assert "private" not in repr(unopened)
    unopened.close()
    assert unopened.wait() is None
    assert not counts
    probe = _pet_llm.ProfileProbe(cfg, False)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(probe.wait)
        assert started.wait(3)
        probe.close()
        probe.close()
        assert waiting.result(timeout=2) is None
    assert disconnected.wait(2)
    assert counts == ["stall"]
    with pytest.raises(RuntimeError, match="consumed"):
        probe.wait()


def test_offline_settings_test_and_fetch_share_provider_mapping_and_hide_errors():
    from tests.native_llm import fixture, plain
    from settings_window.workers import TestConnectionWorker, FetchModelsWorker

    replies = [
        plain({"error": {"message": "secret"}}, 404),
        plain({"choices": [{"message": {"content": "ok"}}]}),
        plain({"data": [{"id": "c"}, {"id": "a"}, None, {"id": 7}]}),
        plain({"error": {"message": "secret"}}, 401),
    ]
    with fixture(*replies) as (port, requests):
        base = f"http://127.0.0.1:{port}/v1"
        seen, errors = [], []
        probe = TestConnectionWorker(base, "secret", "fixture", "responses")
        probe.succeeded.connect(lambda: seen.append(True))
        probe.error.connect(errors.append)
        probe.run()
        listing = FetchModelsWorker(base + "/models", "secret")
        listing.finished.connect(seen.append)
        listing.error.connect(errors.append)
        listing.run()
        listing.run()
    assert seen == [True, ["a", "c"]]
    assert len(errors) == 1 and "401" in errors[0] and "secret" not in errors[0]
    assert [path for path, _, _ in requests] == [
        "/v1/responses", "/v1/chat/completions", "/v1/models", "/v1/models",
    ]
    assert all(headers["User-Agent"] == _pet_llm.OPENAI_COMPAT_USER_AGENT for _, headers, _ in requests)
    assert all(headers["Authorization"] == "Bearer secret" for _, headers, _ in requests)
    assert all(body is None for _, _, body in requests[2:])


def test_connected_settings_do_not_retry_locally_on_owner_failure(monkeypatch):
    from PySide6.QtCore import QObject
    from settings_window.workers import TestConnectionWorker, FetchModelsWorker

    calls = []

    class Owner:
        def worker_call(self, method, profile, cancelled):
            calls.append((method, profile, cancelled()))
            if method == "llm.list_models":
                raise RuntimeError("owner disconnected")
            return True

    def unexpected(*args):
        raise AssertionError("Offline profile must never run after an owner failure")

    monkeypatch.setattr(_pet_llm, "ProfileProbe", unexpected)
    parent = QObject()
    parent._runtime_client = Owner()
    url = "http://127.0.0.1:1/v1"
    probe = TestConnectionWorker(url, "dummy", "model", parent=parent)
    listing = FetchModelsWorker(url + "/models", "dummy", parent=parent)
    failures = []
    listing.error.connect(failures.append)
    probe.run()
    listing.run()
    assert failures == ["owner disconnected"]
    assert [call[0] for call in calls] == ["llm.test_connection", "llm.list_models"]
    assert calls[0][1]["model_id"] == "model"
    assert calls[1][1]["api_url"] == url + "/models"
    assert all(not cancelled for _, _, cancelled in calls)


def test_worker_cancel_and_signal_thread(endpoint):
    # A separate process avoids installing a QCoreApplication before GUI tests.
    url, _, started, disconnected = endpoint
    subprocess.run([sys.executable, "-c", """
from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, Signal, Slot
from bandori_services.network_worker import CancelableNetworkWorker
from bandori_core import _pet_llm
from tests.native_llm import stream_events
import sys
app = QCoreApplication([])
seen = []
class Probe(CancelableNetworkWorker):
    chunk = Signal(str,str)
    def run(self):
        handle = _pet_llm.start(sys.argv[1], {"Authorization":"Bearer qt"}, {"model":"qt", "stream":True}, 3)
        assert self._track_response(handle)
        try:
            for kind, batch in stream_events(handle):
                if kind == "delta":
                    for text, reasoning in batch:
                        self.chunk.emit(text, reasoning)
        finally:
            handle.close()
            self._release_response(handle)
class Receiver(QObject):
    @Slot(str,str)
    def delta(self, text, reasoning):
        seen.append((text, QThread.currentThread()==app.thread()))
receiver=Receiver()
worker=Probe()
worker.chunk.connect(receiver.delta)
worker.start()
QTimer.singleShot(5000, app.quit)
worker.finished.connect(app.quit)
app.exec()
assert worker.wait(2000) and seen==[('qt', True)], seen
""", url], check=True, timeout=12)
    from bandori_services.network_worker import CancelableNetworkWorker

    worker = CancelableNetworkWorker()
    response = _pet_llm.start(url, {}, {"model": "stall", "stream": True}, 5)
    assert worker._track_response(response)
    try:
        assert started.wait(3)
    finally:
        worker.cancel()
    assert disconnected.wait(2)
    assert response.receive() == ("cancelled", None)
    assert worker._active_response is None


def test_size_limit_and_truncated_tools(endpoint):
    url, *_ = endpoint
    with pytest.raises(RuntimeError, match="too large"):
        list(stream_events(stream(url, "oversize")))
    incomplete = {"type": "response.output_item.added", "output_index": 0,
                  "item": {"type": "function_call", "name": "a", "arguments": "{}"}}
    partial = {"choices": [{"delta": {"tool_calls": [{"function": {"name": "a", "arguments": "{"}}]}}]}
    for frame in [incomplete, partial]:
        with pytest.raises(RuntimeError):
            _pet_llm.Replay().feed(f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode(), True)


def test_endpoint_paths_and_history():
    from bandori_llm.llm_api_compat import chat_completions_api_url, models_api_url, supports_openai_responses_api
    url = "https://example.org/custom/responses?version=test"
    assert chat_completions_api_url(url) == "https://example.org/custom/chat/completions?version=test"
    assert models_api_url(url) == "https://example.org/custom/models?version=test"
    assert not supports_openai_responses_api("https://api.openai.com.example.org")
    rules, items = _pet_llm.responses_input([
        {"role": "system", "content": "rules"},
        {"role": "assistant", "content": "text"},
        {"role": "tool", "tool_call_id": "a", "content": "done"},
    ])
    assert rules == "rules"
    assert items[0]["content"] == [{"type": "output_text", "text": "text"}]
    assert items[1] == {"type": "function_call_output", "call_id": "a", "output": "done"}


def test_ordinary_json_instead_of_stream(endpoint):
    events = list(stream_events(stream(endpoint[0], "plain")))
    assert events[0] == ("delta", [("plain", "")])
    assert events[-1][0] == "finished" and events[-1][1]["id"] == "json"


def test_cancel_has_one_terminal_event_and_request_repr_is_private(endpoint):
    handle = _pet_llm.start(endpoint[0], {"Authorization": "Bearer dummy-secret"}, {"model": "stall"}, 3)
    assert "dummy-secret" not in repr(handle) and "stall" not in repr(handle)
    handle.close()
    handle.close()
    assert handle.receive() == ("cancelled", None)
    assert handle.receive() == ("end", None)


def test_cancel_midstream_and_disallow_post_redirects(endpoint):
    url, counts, _, disconnected = endpoint
    handle = _pet_llm.start(url, {}, {"model": "midstream", "stream": True}, 5)
    assert handle.receive() == ("delta", [("first", "")])
    handle.close()
    assert handle.receive() == ("cancelled", None)
    assert handle.receive() == ("end", None)
    assert disconnected.wait(2)
    follow = _pet_llm.start(url, {"X-Token": "dummy"}, {"model": "redirect"}, 5)
    assert follow.id != handle.id
    assert follow.receive() == ("http", (307, ""))
    assert counts == ["midstream", "redirect"]


def test_parallel_calls_and_extensions_survive_every_byte_split():
    calls = [
        {"index": 0, "id": "a", "function": {"name": "a", "arguments": "{"},
         "extra_content": {"google": {"thought_signature": "fixture"}}},
        {"index": 1, "id": "b", "function": {"name": "b", "arguments": "{}"}},
    ]
    events = [
        {"choices": [{"delta": {"tool_calls": calls, "content": "猫🙂", "thinking": "思考"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "}"}, "extra_content": {"google": {"x": 1}}},
        ]}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"total_tokens": 7}},
    ]
    replay = _pet_llm.Replay()
    payload = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\r\n\r\n" for e in events)
    deltas = []
    for byte in payload.encode():
        batch, _ = replay.feed(bytes([byte]), False)
        deltas.extend(batch)
    _, meta = replay.feed(b"data: [DONE]\n\n", True)
    assert deltas == [("猫🙂", "思考")]
    assert meta["finish_reason"] == "tool_calls" and meta["usage"]["total_tokens"] == 7
    assert [c["id"] for c in meta["calls"]] == ["a", "b"]
    assert meta["calls"][0]["extra_content"]["google"] == {"thought_signature": "fixture", "x": 1}
    assert all(c["function"]["arguments"] == "{}" for c in meta["calls"])
