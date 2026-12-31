import json

import pytest

from tests.native_llm import Turn, chat_frame, chat_call, completed, plain, sse


def tool_response(emotion, responses=False):
    function = {"name": "emotion_text", "arguments": json.dumps({"emotion_text": emotion})}
    if responses:
        return plain({"output": [{"type": "reasoning"}, {"type": "function_call", "call_id": "id", **function}]})
    return plain({"choices": [{"message": {"tool_calls": [{"id": "id", "function": function}]}}]})


@pytest.mark.parametrize("responses", [False, True])
def test_forced_emotion_after_complete_reply(responses):
    reply = "[smile]我也很开心！"
    emotion = "明るく嬉しそうに話す"
    stream = sse({"type": "response.output_text.delta", "delta": reply}, completed()) if responses else sse(
        chat_frame(reply))
    turn = Turn(stream, tool_response(emotion, responses), tts_enabled=True, tts_preset="irodori",
                llm_model_id="main-model", llm_api_mode="responses" if responses else "chat")
    assert turn.last["content"] == "我也很开心！" and turn.trace["actions"] == ["smile"]
    assert turn.trace["emotion_text"] == emotion and turn.trace["tool_calls"][-1]["result"] == emotion
    assert len(turn.requests) == 2
    body = turn.bodies[-1]
    assert body["model"] == "main-model"
    assert body["stream"] is False
    assert (body["input"] if responses else body["messages"][-1]["content"]) == reply
    tool, = body["tools"]
    choice = body["tool_choice"]
    if not responses:
        tool, choice = tool["function"], choice["function"]
    assert choice["name"] == tool["name"] == "emotion_text"
    assert tool["parameters"]["required"] == ["emotion_text"]


@pytest.mark.parametrize("enabled,preset", [(False, "irodori"), (True, "qwen3")])
def test_other_modes_do_not_request_emotion(enabled, preset):
    turn = Turn(sse(chat_frame("hello")), tts_enabled=enabled, tts_preset=preset)
    assert len(turn.requests) == 1 and "emotion_text" not in turn.trace


def test_segment_order_and_bad_tool_result_fallback():
    first = chat_call("continue_conversation", content="first")
    turn = Turn(sse(first), tool_response("優しく"), sse(chat_frame("second")), tool_response(["sad"]),
                tts_enabled=True, tts_preset="irodori", llm_auto_continue_enabled=True)
    assert turn.terminal == "done"
    assert [m["content"] for m in turn.messages] == ["first", "second"]
    assert [m["tool_trace"]["emotion_text"] for m in turn.messages] == ["優しく", "自然で落ち着いた口調で話す"]
    assert [b["stream"] for b in turn.bodies] == [True, False, True, False]
