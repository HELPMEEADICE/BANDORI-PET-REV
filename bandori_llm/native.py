"""Qt workers own signals and tool execution. Native handles own I/O."""
from dataclasses import dataclass
from io import BytesIO
import json
import urllib.error
import urllib.request

from bandori_core import _pet_llm


@dataclass(repr=False)
class Request:
    full_url: str
    headers: dict
    body: dict | None = None

    @property
    def data(self):
        # Only the guarded screen transport and injected openers need bytes.
        return json.dumps(self.body, ensure_ascii=False).encode() if self.body is not None else None

    def get_header(self, name):
        return next((v for k, v in self.headers.items() if k.lower() == name.lower()), None)

    def guarded_request(self):
        return urllib.request.Request(self.full_url, data=self.data, headers=self.headers)


def open_request(request, timeout):
    return _pet_llm.start(request.full_url, request.headers, request.body, timeout)


def receive(handle):
    kind, payload = handle.receive()
    if kind == "http":
        code, hint = payload
        message = hint or f"HTTP {code}"
        data = json.dumps({"error": {"message": message}}).encode()
        raise urllib.error.HTTPError("", code, message, {}, BytesIO(data))
    if kind in ("cancelled", "end"):
        raise InterruptedError("LLM request cancelled")
    return kind, payload


def read_json(response):
    if isinstance(response, _pet_llm.Handle):
        try:
            kind, value = receive(response)
            if kind != "json":
                raise RuntimeError("Expected JSON response")
            return value
        finally:
            response.close()
    with response:
        return json.load(response)


def request_json(worker, request, timeout):
    if worker.cancelled():
        return None
    response = open_request(request, timeout)
    if not worker._track_response(response):
        return None
    try:
        return read_json(response)
    finally:
        worker._release_response(response)


def events(response):
    if isinstance(response, _pet_llm.Handle):
        while True:
            kind, payload = receive(response)
            yield kind, payload
            if kind == "finished":
                return
    else:
        # Explicitly supplied file-like transport, including offline fixtures.
        decoder = _pet_llm.Replay()
        while True:
            chunk = response.read(16384)
            batch, metadata = decoder.feed(chunk, not chunk)
            if batch:
                yield "delta", batch
            if not chunk:
                yield "finished", metadata
                return
