"""Exercise the production delta channels instead of a mocked Python worker."""
import json

import pytest

from tests.native_llm import Turn, agent, chat_frame, completed, responses_call, sse


@pytest.mark.parametrize("responses", [False, True])
def test_interleaved_stream_keeps_wire_and_display_order(responses):
    if responses:
        frame = sse(
            *({"type": f"response.{kind}.delta", "delta": text} for kind, text in (
                ("output_text", "猫"), ("reasoning_text", "B"), ("output_text", "A"),
                ("reasoning_text", "C"), ("reasoning_text", "D"), ("output_text", "尾"))),
            completed(),
        )
    else:
        frame = sse(
            *({"choices": [{"delta": {"content": text, "reasoning_content": thought}}]}
              for text, thought in (("猫", ""), ("A", "B"), ("", "C"), ("尾", "D"))))
    turn = Turn(frame, llm_api_mode="responses" if responses else "chat")
    assert turn.deltas == [["猫", ""], ["", "B"], ["A", ""], ["", "C"], ["", "D"], ["尾", ""]]
    assert turn.last["content"] == "猫A尾" and turn.last["reasoning"] == "BCD"
    assert turn.trace["llm_usage"]["output_tokens"] == agent("text", "猫BACD尾")


def test_responses_without_id_replays_normalized_calls_and_keeps_user_input():
    answer = 'reply {"sources":[{"url":"one","title":"Title"},{"url":"one"},{"url":"two"}]}'
    turn = Turn(sse(responses_call("poke_user", call_id=""), completed()),
                sse({"type": "response.output_text.delta", "delta": answer}, completed()),
                text="question", llm_api_mode="responses")
    first, second = turn.bodies
    assert "previous_response_id" not in first and "previous_response_id" not in second
    assert second["input"][:-2] == first["input"]
    assert second["input"][-2] == {
        "type": "function_call", "name": "poke_user", "arguments": "{}", "call_id": "call_0_0",
    }
    assert second["input"][-1]["call_id"] == "call_0_0"
    assert turn.last["content"] == "reply"
    assert turn.trace["web_search_sources"] == [{"url": "one", "title": "Title"}, {"url": "two", "title": "two"}]
    assert [item["content"] for item in turn.history] == ["question", "reply"]


def test_current_tool_snapshot_is_counted_once_and_removed_after_replay():
    frame = {"choices": [{"delta": {"reasoning_content": "思考", "tool_calls": [
        {"index": 0, "id": "tool", "function": {"name": "poke_user", "arguments": "{"}},
    ]}}]}
    remainder = {"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "}"}},
    ]}, "finish_reason": "tool_calls"}]}
    turn = Turn(sse(frame, remainder), sse(chat_frame("answer")))
    expected = agent("text", "思考poke_user{}") + agent("text", "answer")
    assert turn.trace["llm_usage"]["output_tokens"] == expected
    assert len(turn.trace["tool_calls"]) == 1
    assert json.loads(turn.trace["tool_calls"][0]["arguments"]) == {}
