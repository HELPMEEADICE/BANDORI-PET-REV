import asyncio
import base64
import io
import threading
import wave
from contextlib import aclosing
from dataclasses import dataclass
from urllib.parse import quote, urlsplit


SAMPLE_RATE = 24000
QWEN_PCM_MEDIA_TYPE = "pcm_s16le"
PCM_WAV_HEADER_SIZE = 44
_CONTINUOUS_TEXT_LIMIT = 4096
_PROBE_TIMEOUT = 2


class TTSInput:
    """Pass reply deltas from Qt to the TTS worker and keep text for HTTP fallback."""

    def __init__(self):
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._finished = threading.Event()
        self._listener = None
        self.final_text: str | None = None
        self.speed_rate = 1.0

    def append(self, text: str):
        with self._lock:
            if not text or self._finished.is_set():
                return
            self._chunks.append(text)
            if self._listener is not None:
                loop, pending = self._listener
                loop.call_soon_threadsafe(pending.put_nowait, text)

    def finish(self, speed_rate: float = 1.0, *, final_text: str | None = None):
        with self._lock:
            if self._finished.is_set():
                return
            self.final_text = final_text
            self.speed_rate = speed_rate
            self._finished.set()
            if self._listener is not None:
                loop, pending = self._listener
                loop.call_soon_threadsafe(pending.put_nowait, None)

    def wait_for_text(self) -> str:
        self._finished.wait()
        return self.final_text if self.final_text is not None else "".join(self._chunks)

    async def deltas(self):
        loop = asyncio.get_running_loop()
        pending: asyncio.Queue[str | None] = asyncio.Queue()
        with self._lock:
            for text in self._chunks:
                pending.put_nowait(text)
            if self._finished.is_set():
                pending.put_nowait(None)
            self._listener = (loop, pending)
        try:
            while (text := await pending.get()) is not None:
                yield text
        finally:
            with self._lock:
                self._listener = None


@dataclass(frozen=True)
class QwenTTSService:
    base_url: str
    model: str
    voice: str
    continuous: bool

    @classmethod
    def probe(cls, session, base_url: str, character: str):
        try:
            with session.get(base_url + "healthz", timeout=_PROBE_TIMEOUT) as response:
                response.raise_for_status()
                health = response.json()
            model = health.get("model")
            voice = health.get("default_voice")
            if not isinstance(model, str) or not model or not isinstance(voice, str) or not voice:
                return None
        except Exception:
            return None

        capabilities = health.get("capabilities")
        continuous = isinstance(capabilities, dict) and capabilities.get("continuous_text_to_audio") is True
        try:
            with session.get(base_url + "v1/voices", timeout=_PROBE_TIMEOUT) as response:
                response.raise_for_status()
                voices = response.json()["data"]
            matches = [
                profile for profile in voices
                if isinstance(profile, dict) and isinstance(profile.get("voice"), str) and profile["voice"]
                and (not profile.get("supported_models") or model in profile["supported_models"])
            ]
            voice = next(
                (profile["voice"] for profile in matches if profile["voice"] == character),
                next((profile["voice"] for profile in matches if profile.get("speaker_name") == character), voice),
            )
        except Exception:
            pass
        return cls(base_url, model, voice, continuous)

    def audio_url(self, audio_id: str) -> str:
        return self.base_url + "v1/audio/" + quote(audio_id, safe="")

    async def stream(self, text_input: TTSInput, language: str, on_text, on_audio):
        import aiohttp

        http_url = urlsplit(self.base_url + "api-ws/v1/realtime")
        url = http_url._replace(scheme="wss" if http_url.scheme == "https" else "ws").geturl()
        async with aiohttp.ClientSession(trust_env=True) as session, aclosing(text_input.deltas()) as deltas:
            pending = await anext(deltas, None)
            while pending is not None:
                websocket = await asyncio.wait_for(session.ws_connect(url), _PROBE_TIMEOUT)
                async with websocket:
                    await self._configure_session(websocket, language)
                    sender = asyncio.create_task(_send_deltas(websocket, deltas, pending, on_text))
                    receiver = asyncio.create_task(_receive_audio(websocket, on_audio))
                    try:
                        pending, _ = await asyncio.gather(sender, receiver)
                    finally:
                        sender.cancel()
                        receiver.cancel()
                        await asyncio.gather(sender, receiver, return_exceptions=True)
                if pending == "":
                    pending = await anext(deltas, None)

    async def _configure_session(self, websocket, language: str):
        created = await _receive_event(websocket, _PROBE_TIMEOUT)
        capabilities = created.get("session", {}).get("capabilities", {})
        if created.get("type") != "session.created" or capabilities.get("continuous_text_to_audio") is not True:
            raise ValueError("TTS WebSocket did not confirm continuous input support")
        await websocket.send_json({
            "type": "session.update",
            "session": {
                "model": self.model, "voice": self.voice, "language_type": language,
                "mode": "server_commit", "continuous": True,
                "response_format": "pcm", "sample_rate": SAMPLE_RATE,
            },
        })
        updated = await _receive_event(websocket, _PROBE_TIMEOUT)
        options = updated.get("session", {})
        if (updated.get("type") != "session.updated" or options.get("continuous") is not True
                or options.get("response_format") != "pcm" or options.get("sample_rate") != SAMPLE_RATE):
            raise ValueError("TTS WebSocket did not enable continuous input")


async def _send_deltas(websocket, deltas, pending: str, on_text) -> str | None:
    remaining = _CONTINUOUS_TEXT_LIMIT
    while remaining and pending is not None:
        text, pending = pending[:remaining], pending[remaining:]
        await websocket.send_json({"type": "input_text_buffer.append", "text": text})
        on_text(text)
        remaining -= len(text)
        if remaining:
            pending = await anext(deltas, None)
    await websocket.send_json({"type": "session.finish"})
    return pending


async def _receive_audio(websocket, on_audio):
    while True:
        event = await _receive_event(websocket, 120)
        if event.get("type") == "response.audio.delta":
            on_audio(decode_pcm_delta(event["delta"]))
        elif event.get("type") == "response.done" and event["response"]["status"] != "completed":
            raise ValueError("TTS WebSocket response was incomplete")
        elif event.get("type") == "session.finished":
            return


async def _receive_event(websocket, timeout: float) -> dict:
    event = await asyncio.wait_for(websocket.receive_json(), timeout)
    if event.get("type") == "error":
        raise ValueError(event.get("error", {}).get("message") or "TTS WebSocket error")
    return event


def decode_pcm_delta(delta: str) -> bytes:
    pcm = base64.b64decode(delta, validate=True)
    if len(pcm) % 2:
        raise ValueError("Incomplete PCM16 sample")
    return pcm


def qwen_pcm_as_wav(pcm: bytes) -> bytes:
    """Wrap Qwen audio for recipients that expect WAV."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(pcm)
    return buffer.getvalue()
