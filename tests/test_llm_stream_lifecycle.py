import copy
from io import BytesIO
from urllib.error import HTTPError

import pytest

from bandori_llm import llm_manager as llm
from bandori_llm.stream_text import StreamText


@pytest.fixture(params=(llm.LLMStreamWorker, llm.ResponsesStreamWorker))
def worker(request):
    return request.param("https://example.org", "", "fixture", [], web_search=True)


def test_interleaved_stream_keeps_wire_and_display_order(worker):
    chunks = []
    worker.chunk_received.connect(lambda *pair: chunks.append(pair))
    worker._apply_batch([("猫", ""), ("A", "B"), ("", "C")])
    worker._apply_batch([("尾", "D")])
    assert chunks == [("猫", ""), ("", "B"), ("A", ""), ("", "C"), ("", "D"), ("尾", "")]
    assert worker._full_text == "猫A尾"
    assert worker._reasoning_text == "BCD"
    assert worker._text.output([{"function": {"name": "a", "arguments": "{}"}}]) == "猫BACD尾a{}"


def test_interrupt_during_reasoning_suppresses_same_delta_content(worker):
    seen = []

    def stop(*chunk):
        seen.append(chunk)
        worker.requestInterruption()

    worker.chunk_received.connect(stop)
    worker._apply_batch([("hidden", "first"), ("late", "")])
    assert seen == [("", "first")]
    assert worker._cancel_event.is_set()
    assert worker._full_text == ""


def test_cancel_before_run_skips_prefetch_and_network(worker, monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "_prefetch_web_search_context", lambda *_: calls.append("prefetch"))
    monkeypatch.setattr(worker, "_stream_once", lambda *_: calls.append("request"))
    worker.finished.connect(lambda *_: calls.append("finished"))
    worker.error.connect(lambda *_: calls.append("error"))
    worker.cancel()
    worker.run()
    assert not calls


def test_cancelled_http_error_is_closed_without_signals(worker, monkeypatch):
    body = BytesIO(b"discard")
    results = []

    def reject(*args):
        worker.cancel()
        raise HTTPError("", 400, "rejected", {}, body)

    monkeypatch.setattr(worker, "_stream_once", reject)
    worker.finished.connect(lambda *_: results.append("finished"))
    worker.error.connect(results.append)
    worker.run()
    assert body.closed
    assert not results


def test_responses_without_id_replays_normalized_calls_and_extra_messages(monkeypatch):
    history = [{"role": "user", "content": "question"}]
    worker = llm.ResponsesStreamWorker("https://example.org", "", "fixture", history)
    requests, results = [], []

    def stream(items, instructions, tools, previous):
        requests.append((copy.deepcopy(items), previous))
        if len(requests) == 1:
            worker._stream_tool_calls = [{"function": {"name": "lookup", "arguments": "{}"}}]
        else:
            worker._apply_batch([('reply {"sources":[{"url":"one"},{"url":"two"}]}', "")])

    monkeypatch.setattr(worker, "_stream_once", stream)
    monkeypatch.setattr(llm, "run_local_tool_call", lambda *_: {
        "content": "1. Title\nURL: one", "extra_messages": [None, {"role": "user", "content": "more"}],
    })
    worker.finished.connect(lambda *args: results.append(args))
    worker.run()
    assert len(requests) == 2
    first, second = requests
    assert not first[1] and not second[1]
    assert second[0][:-3] == first[0]
    assert second[0][-3] == {
        "type": "function_call", "name": "lookup", "arguments": "{}", "call_id": "call_0_0",
    }
    assert second[0][-2]["call_id"] == "call_0_0"
    assert second[0][-1]["content"][0]["text"] == "more"
    assert results == [("reply", "", [{"url": "one", "title": "Title"}, {"url": "two", "title": "two"}])]
    assert history == [{"role": "user", "content": "question"}]


def test_single_channel_estimate_includes_only_current_tool_snapshot():
    text = StreamText()
    text.append("思考", reasoning=True)
    assert text.output([]) == "思考"
    assert text.output([{"function": {"name": "lookup", "arguments": "{}"}}]) == "思考lookup{}"
    assert text.output([]) == "思考"
