"""Offline contract for Rust chat, Responses, storage and managed MCP."""
import pytest

from tests.native_llm import Turn, chat_call, chat_frame, completed, plain, responses_call, sse


def test_stream_contract():
    wire = (
        'data: {"choices":[{"delta":{"reasoning_content":"考","content":"猫🙂"}}]}\r\n\r\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"total_tokens":9}}\n\n'
        'data: [DONE]\n\n'
    ).encode()
    # A credential also authorizes the separate memory extractor. It may
    # complete after chat and is confined to the same loopback server.
    turn = Turn((200, wire), plain({"choices": [{"message": {"content": "{}"}}]}),
                key=True, text="こんにちは", llm_model_id="deepseek", llm_enable_thinking=True)
    assert turn.deltas == [["", "考"], ["猫🙂", ""]]
    assert turn.trace["llm_usage"]["total_tokens"] == 9
    assert turn.history[-1] == turn.last and turn.last["content"] == "猫🙂"
    path, headers, body = turn.requests[0]
    assert path == "/v1/chat/completions"
    assert headers.get_all("Content-Type") == ["application/json"]
    assert headers["Authorization"] == "Bearer dummy"
    assert body.pop("tools") and body.pop("tool_choice") == "auto"
    messages = body.pop("messages")
    assert messages[0]["role"] == "system" and messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "こんにちは"}
    assert body == {"model": "deepseek", "stream": True, "thinking": {"type": "enabled"},
                    "reasoning_effort": "medium"}
    if len(turn.requests) == 2:
        assert turn.bodies[1]["stream"] is False and "tools" not in turn.bodies[1]


def test_responses_and_nonstream_contract():
    turn = Turn(sse(responses_call("poke_user"), completed(id="prev")),
                sse({"type": "response.output_text.delta", "delta": "ok"},
                    completed(id="r", usage={"total_tokens": 8})), llm_api_mode="responses")
    assert turn.last["content"] == "ok"
    assert turn.trace["llm_usage"]["total_tokens"] >= 8
    assert all(path == "/v1/responses" and "Authorization" not in h for path, h, _ in turn.requests)
    assert turn.bodies[1]["previous_response_id"] == "prev"
    assert [item["type"] for item in turn.bodies[1]["input"]] == ["function_call_output"]
    answer = Turn(plain({"choices": [{"message": {"content": "answer", "thinking": "thought"}}]}))
    assert (answer.last["content"], answer.last["reasoning"]) == ("answer", "thought")


@pytest.mark.parametrize("cancel", [False, True])
def test_chat_round_trip_and_interrupt_across_native_mcp(cancel):
    name = "mcp__pet__bandori_health"
    frame = chat_call(name, call_id="health-id")
    turn = Turn(sse(frame), sse(chat_frame("fine")), mcp="stall" if cancel else "bundled")
    assert name in [t["function"]["name"] for t in turn.bodies[0]["tools"]]
    if cancel:
        assert turn.terminal == "cancelled" and turn.cancel_ms < 1000
        assert len(turn.requests) == 1 and turn.mcp_calls == 1
        assert not turn.messages and len(turn.history) == 1
    else:
        assert turn.last["content"] == "fine" and len(turn.requests) == 2
        assert turn.bodies[1]["messages"][-1] == {
            "role": "tool", "tool_call_id": "health-id", "content": "BandoriPet MCP server is running."
        }
