import asyncio
import base64
import json
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from aiohttp import web

from bandori_audio.tts_common import TTSStreamText
from bandori_audio.tts_manager import TTSRequestWorker
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE, TTSInput


_PCM = b"\x01\x02\x03\x04"
_DELTA = base64.b64encode(_PCM).decode()


class _QwenStub:
    def __init__(self, capabilities, *, legacy=False, websocket_error=None):
        self.capabilities = capabilities
        self.websocket_error = websocket_error
        self.events = []
        self.http_requests = []
        self.closed = threading.Event()
        self.app = web.Application()
        if legacy:
            self.app.router.add_post("/", self.legacy_speech)
        else:
            self.app.router.add_get("/healthz", self.health)
            self.app.router.add_get("/v1/voices", self.voices)
            self.app.router.add_get("/api-ws/v1/realtime", self.realtime)
            self.app.router.add_post("/v1/audio/speech", self.http_speech)

    async def health(self, _request):
        return web.json_response({"model": "model", "default_voice": "default", **self.capabilities})

    async def voices(self, _request):
        return web.json_response({"data": [{"voice": "voice", "speaker_name": "kasumi", "supported_models": ["model"]}]})

    async def realtime(self, request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        try:
            session = {**self.capabilities, "model": "model", "voice": "default"}
            await socket.send_json({"type": "session.created", "session": session})
            async for message in socket:
                event = message.json()
                self.events.append(event)
                if event["type"] == "session.update":
                    if self.websocket_error == "update":
                        await socket.send_json({"type": "error", "error": {"message": "update rejected"}})
                    else:
                        await socket.send_json({"type": "session.updated", "session": event["session"]})
                elif event["type"] == "input_text_buffer.append":
                    await socket.send_json({"type": "response.audio.delta", "delta": _DELTA})
                    if self.websocket_error == "audio":
                        await socket.send_json({"type": "error", "error": {"message": "inference failed"}})
                elif event["type"] == "session.finish":
                    await socket.send_json({"type": "response.done", "response": {"status": "completed"}})
                    await socket.send_json({"type": "session.finished"})
                    break
        finally:
            self.closed.set()
        return socket

    async def http_speech(self, request):
        self.http_requests.append(await request.json())
        body = json.dumps({"output": {"audio": {"data": _DELTA}}}) + "\n"
        return web.Response(text=body, content_type="application/x-ndjson")

    async def legacy_speech(self, request):
        self.http_requests.append(await request.json())
        return web.Response(body=b"audio", content_type="audio/ogg")


@contextmanager
def _serve(app):
    ready = Future()

    async def serve():
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            stop = asyncio.Event()
            ready.set_result((asyncio.get_running_loop(), stop, runner.addresses[0][1]))
            await stop.wait()
        finally:
            await runner.cleanup()

    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    loop, stop, port = ready.result(timeout=5)
    try:
        yield f"http://127.0.0.1:{port}/"
    finally:
        loop.call_soon_threadsafe(stop.set)
        thread.join(5)


@contextmanager
def _speak(url, text_input, **config):
    worker = TTSRequestWorker(0, 1, text_input, "kasumi", {"tts_api_url": url, **config})
    first_audio = threading.Event()
    audio = []
    emit_audio = worker._emit_audio

    def capture(data, media_type="wav"):
        emit_audio(data, media_type)
        audio.append((data, media_type))
        first_audio.set()

    with patch.object(worker, "_emit_audio", new=capture), patch.object(worker, "_apply_qwen_lora"):
        worker.start()
        try:
            yield worker, first_audio, audio
        finally:
            if worker.isRunning():
                worker.cancel()
                assert worker.wait(5000)


_CONTINUOUS = {"capabilities": {"continuous_text_to_audio": True}}


def test_continuous_audio_arrives_before_llm_finishes_and_preserves_deltas():
    server = _QwenStub(_CONTINUOUS)
    text_input = TTSInput()
    text_input.append("Hello, ")
    with _serve(server.app) as url, _speak(url, text_input) as (worker, first_audio, audio):
        assert first_audio.wait(5)
        assert worker.isRunning()
        text_input.append("world!")
        text_input.finish()
        assert worker.wait(5000)

    assert server.events[0]["session"] == {
        "model": "model", "voice": "voice", "language_type": "Chinese", "mode": "server_commit",
        "continuous": True, "response_format": "pcm", "sample_rate": 24000,
    }
    assert server.events[1:] == [
        {"type": "input_text_buffer.append", "text": "Hello, "},
        {"type": "input_text_buffer.append", "text": "world!"},
        {"type": "session.finish"},
    ]
    assert not server.http_requests
    assert audio == [(_PCM, QWEN_PCM_MEDIA_TYPE)] * 2


def test_continuous_input_opens_a_new_session_at_the_backend_limit():
    server = _QwenStub(_CONTINUOUS)
    text_input = TTSInput()
    text = "你好" * 2048
    text_input.append(text + "继续。")
    text_input.finish()
    with _serve(server.app) as url, _speak(url, text_input) as (worker, _, audio):
        assert worker.wait(5000)

    assert [event["type"] for event in server.events] == [
        "session.update", "input_text_buffer.append", "session.finish",
        "session.update", "input_text_buffer.append", "session.finish",
    ]
    assert [server.events[1]["text"], server.events[4]["text"]] == [text, "继续。"]
    assert len(audio) == 2
    assert not server.http_requests


@pytest.mark.parametrize("capabilities,legacy,websocket_error", [
    ({}, True, None),
    ({}, False, None),
    ({"capabilities": {"continuous_text_to_audio": False}}, False, None),
    ({"capabilities": {"continuous_text_to_audio": "true"}}, False, None),
    (_CONTINUOUS, False, "update"),
])
def test_missing_capability_or_rejected_session_falls_back_to_semi_streaming(capabilities, legacy, websocket_error):
    server = _QwenStub(capabilities, legacy=legacy, websocket_error=websocket_error)
    text_input = TTSInput()
    text_input.append("Hello ")
    with _serve(server.app) as url, _speak(url, text_input) as (worker, first_audio, audio):
        assert not first_audio.wait(0.15)
        text_input.append("world!")
        text_input.finish()
        assert first_audio.wait(5)
        assert worker.wait(5000)

    assert len(server.events) == (1 if websocket_error else 0)
    [request] = server.http_requests
    assert request["text"] == "Hello world!"
    if legacy:
        assert request["stream_mode"] == "normal"
        assert audio == [(b"audio", "ogg")]
    else:
        assert request["stream"] is True
        assert audio == [(_PCM, QWEN_PCM_MEDIA_TYPE)]


@pytest.mark.parametrize("inference_fails", [False, True])
def test_disconnect_or_failure_after_audio_does_not_replay_over_http(inference_fails):
    server = _QwenStub(_CONTINUOUS, websocket_error="audio" if inference_fails else None)
    text_input = TTSInput()
    text_input.append("你好！")
    with _serve(server.app) as url, _speak(url, text_input) as (worker, first_audio, audio):
        assert first_audio.wait(5)
        if not inference_fails:
            worker.cancel()
        assert worker.wait(5000)
        assert server.closed.wait(5)
    assert len(audio) == 1
    assert not server.http_requests


def test_stream_text_preserves_whitespace_and_filters_split_metadata():
    cleaner = TTSStreamText()
    chunks = ['Hello [smi', 'le]wor', 'ld { "web_search_', 'sources" : ', '[{"title":"ref"}', ']} again!']
    assert "".join(cleaner.append(chunk) for chunk in chunks) == "Hello world  again!"


def test_audio_signals_capture_lip_text_at_emission_and_skip_cancelled_audio():
    worker = TTSRequestWorker(2, 3, "Hello", "kasumi", {})
    worker.prepared_language = "English"
    audio = []
    worker.audio_ready.connect(lambda *args: audio.append(args))
    worker._append_prepared_text("Hello")
    worker._emit_qwen_pcm(_PCM)
    worker._append_prepared_text(" world")
    worker._emit_qwen_pcm(_PCM)
    worker._emit_qwen_pcm(_PCM)
    worker.cancel()
    worker._emit_qwen_pcm(_PCM)

    assert audio == [
        (2, 3, _PCM, QWEN_PCM_MEDIA_TYPE, ("Hello", "English", False)),
        (2, 3, _PCM, QWEN_PCM_MEDIA_TYPE, (" world", "English", True)),
        (2, 3, _PCM, QWEN_PCM_MEDIA_TYPE, None),
    ]
