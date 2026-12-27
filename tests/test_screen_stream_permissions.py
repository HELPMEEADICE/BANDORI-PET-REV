"""Exercise both real tool loops using only synthetic captures and in-memory SSE."""

import io
import json
import urllib.request
from types import SimpleNamespace

import pytest

from bandori_llm import llm_manager as llm
from bandori_platform import capture_safety
from bandori_tools import computer_tools


IMAGE = "data:image/png;base64,tiny"


def _reply(protocol, tool):
    calls = [{"name": tool, "arguments": "{}"}] if tool else []
    if protocol == "chat":
        delta = {"tool_calls": [
            {"id": "call_1", "index": 0, "type": "function", "function": call} for call in calls
        ]}
        event = {"choices": [{"delta": delta, "finish_reason": "tool_calls" if tool else "stop"}]}
    else:
        response = {"output": [
            {"id": "fc_1", "call_id": "call_1", "type": "function_call", **call} for call in calls
        ]}
        if protocol == "responses":
            response["id"] = "resp_1"
        event = {"type": "response.completed", "response": response}
    return io.BytesIO(f"data: {json.dumps(event)}\n\n".encode())


@pytest.fixture(params=["chat", "responses", "responses-replay"])
def stream(request, monkeypatch):
    protocol = request.param
    cls = llm.LLMStreamWorker if protocol == "chat" else llm.ResponsesStreamWorker
    config = {"computer_use_enabled": True, "computer_use_allow_screenshot": True}
    worker = cls("https://model.invalid/v1", "key", "model", [], tool_config=config)
    state = SimpleNamespace(
        worker=worker, config=config, bodies=[], grabs=[], errors=[], before=None, after=None,
        tools=["computer_screenshot"],
    )
    worker.error.connect(state.errors.append)

    def grab(limit, *, before_grab):
        if state.before:
            state.before()
        before_grab()
        state.grabs.append(limit)
        if state.after:
            state.after()
        return IMAGE, SimpleNamespace(output=(640, 360), desktop=(0, 0, 1280, 720))

    def send(req, timeout):
        state.bodies.append(json.loads(req.data))
        return _reply(protocol, state.tools.pop(0) if state.tools else None)

    def safe():
        return capture_safety.Safety("safe", "test")

    monkeypatch.setattr(capture_safety, "check_capture_safety", safe)
    monkeypatch.setattr(computer_tools, "check_capture_safety", safe, raising=False)
    monkeypatch.setattr(computer_tools, "capture_snapshot", grab)
    monkeypatch.setattr(urllib.request, "urlopen", send)
    return state


def test_workers_keep_separate_screen_sessions_and_private_traces(stream):
    first = stream.worker
    other = type(first)("https://model.invalid/v1", "key", "model", [], tool_config=stream.config)
    assert first._tool_config["_computer_session"] is not other._tool_config["_computer_session"]
    first.run()
    assert not stream.errors
    assert len(stream.grabs) == 1
    assert len(stream.bodies) == 2
    assert IMAGE not in json.dumps(stream.bodies[0])
    assert IMAGE in json.dumps(stream.bodies[1])
    assert not other.tool_trace
    first._record_tool_call(
        {"function": {"name": "computer_type", "arguments": "private input"}}, "private result"
    )
    assert "private" not in json.dumps(first.tool_trace)
    for entry in first.tool_trace:
        assert not entry.get("arguments") and not entry.get("result")


@pytest.mark.parametrize("revoke_after", [1, 2], ids=["pending", "already-sent"])
def test_original_config_revocation_blocks_pending_and_replayed_images(stream, monkeypatch, revoke_after):
    # Revoke after the tool has returned a valid image, independently of its
    # post-capture check. A later round may reference it by previous_response_id.
    if revoke_after == 2:
        stream.tools.append("unknown_tool")  # Trigger a follow-up without any new capture or side effect.
    dispatch = llm.run_local_tool_call
    dispatched = []

    def revoke(name, arguments, config):
        result = dispatch(name, arguments, config)
        dispatched.append((name, IMAGE in json.dumps(result["extra_messages"])))
        if len(dispatched) == revoke_after:
            stream.config["computer_use_allow_screenshot"] = False
        return result

    monkeypatch.setattr(llm, "run_local_tool_call", revoke)
    stream.worker.run()
    assert dispatched == [("computer_screenshot", True), ("unknown_tool", False)][:revoke_after]
    assert len(stream.bodies) == revoke_after
    if revoke_after == 2:
        assert IMAGE in json.dumps(stream.bodies[1])
    assert stream.errors
    assert IMAGE not in str(stream.errors)


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("reason", ["cancel", "revoke"])
def test_interruption_during_capture_never_returns_or_sends_the_image(stream, monkeypatch, phase, reason):
    interrupted = []
    results = []
    dispatch = llm.run_local_tool_call

    def interrupt():
        interrupted.append(phase)
        if reason == "cancel":
            stream.worker._cancel_event.set()
        else:
            stream.config["computer_use_enabled"] = False

    def observe(*args):
        result = dispatch(*args)
        results.append(result)
        return result

    monkeypatch.setattr(llm, "run_local_tool_call", observe)
    setattr(stream, phase, interrupt)
    stream.worker.run()
    assert interrupted == [phase]
    assert len(stream.grabs) == int(phase == "after")
    assert IMAGE not in json.dumps(results)
    assert IMAGE not in json.dumps(stream.bodies)
