import io
import json
from unittest.mock import patch

import pytest

from bandori_chat.chat_config_snapshots import tool_config_snapshot
from bandori_llm.llm_manager import LLMStreamWorker, ResponsesStreamWorker


def make_worker(cls, enabled=True, preset="irodori"):
    config = tool_config_snapshot({"tts_enabled": enabled, "tts_preset": preset}, include_chat_keys=True)
    return cls("https://example.com/v1", "key", "main-model", [], tool_config=config)


def tool_response(emotion, responses=False):
    function = {"name": "emotion_text", "arguments": json.dumps({"emotion_text": emotion})}
    if responses:
        data = {"output": [{"type": "reasoning"}, {"type": "function_call", "call_id": "id", **function}]}
    else:
        data = {"choices": [{"message": {"tool_calls": [{"id": "id", "function": function}]}}]}
    return io.BytesIO(json.dumps(data).encode())


@pytest.mark.parametrize("cls", [LLMStreamWorker, ResponsesStreamWorker])
def test_forced_emotion_after_complete_reply(cls):
    worker = make_worker(cls)
    responses = cls is ResponsesStreamWorker
    reply = "[smile]我也很开心！"
    emotion = "明るく嬉しそうに話す"
    results = []
    worker.finished.connect(lambda text, *_: results.append((text, worker.take_speech_emotion())))
    with (
        patch.object(worker, "_stream_once", side_effect=lambda *_: setattr(worker, "_full_text", reply)),
        patch.object(worker, "_open_response", return_value=tool_response(emotion, responses)) as request,
    ):
        worker.run()
    assert results == [(reply, emotion)]
    request.assert_called_once()
    body = json.loads(request.call_args.args[0].data)
    assert body["model"] == "main-model"
    assert body["stream"] is False
    assert (body["input"] if responses else body["messages"][-1]["content"]) == reply
    assert len(body["tools"]) == 1
    tool = body["tools"][0]
    choice = body["tool_choice"]
    if not responses:
        tool, choice = tool["function"], choice["function"]
    assert choice["name"] == tool["name"] == "emotion_text"
    assert tool["parameters"]["required"] == ["emotion_text"]
    assert worker.tool_trace[-1]["result"] == emotion


@pytest.mark.parametrize("enabled,preset", [(False, "irodori"), (True, "qwen3")])
def test_other_modes_do_not_request_emotion(enabled, preset):
    worker = make_worker(LLMStreamWorker, enabled, preset)
    with patch.object(worker, "_open_response") as request:
        worker._finish_speech_emotion("hello", responses=False)
    request.assert_not_called()
    assert not worker.take_speech_emotion()


def test_segment_order_and_bad_tool_result_fallback():
    worker = make_worker(LLMStreamWorker)
    with patch.object(worker, "_open_response", side_effect=[tool_response("優しく"), tool_response(["sad"])]):
        worker._finish_speech_emotion("first", responses=False)
        worker._finish_speech_emotion("second", responses=False)
    assert worker.take_speech_emotion() == "優しく"
    assert worker.take_speech_emotion() == "自然で落ち着いた口調で話す"
    assert not worker.take_speech_emotion()
