"""Rust streaming decoder and full tool-loop tests with fixed provider frames."""
import json
import unittest

from bandori_core import _pet_llm
from tests.native_llm import Turn, chat_call, chat_frame, completed, plain, responses_call, sse


def decode(*events):
    _, data = sse(*events)
    _, meta = _pet_llm.Replay().feed(data, True)
    return meta["calls"]


def get_call(frame):
    return frame["choices"][0]["delta"]["tool_calls"][0]


class ResponsesToolRuntimeTests(unittest.TestCase):
    def test_chat_tool_call_negative_index_does_not_overwrite_previous_call(self):
        one = chat_call("first", call_id="a")
        two = chat_call("second", call_id="b")
        get_call(two)["index"] = -1
        calls = decode(one, two)
        self.assertEqual([c["function"]["name"] for c in calls], ["first", "second"])

    def test_chat_tool_call_oversized_index_does_not_allocate_sparse_entries(self):
        frame = chat_call("first", call_id="call-first")
        get_call(frame)["index"] = 10000
        calls = decode(frame)
        self.assertEqual([c["id"] for c in calls], ["call-first"])

    def test_responses_invalid_output_indexes_do_not_merge_distinct_calls(self):
        frames = [dict(responses_call("poke_user", call_id=key, id=key), output_index=-1)
                  for key in ("fc-first", "fc-second")]
        calls = decode(*frames, completed())
        self.assertEqual([c["id"] for c in calls], ["fc-first", "fc-second"])

    def test_missing_tool_call_ids_are_unique_across_calls_and_rounds(self):
        frame = chat_call("poke_user", call_id="")
        frame["choices"][0]["delta"]["tool_calls"].append(dict(get_call(frame), index=1))
        turn = Turn(sse(frame), sse(frame), sse(chat_frame("done")))
        self.assertEqual(turn.last["content"], "done")
        ids = [m["tool_call_id"] for m in turn.bodies[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(ids, ["call_0_0", "call_0_1", "call_1_0", "call_1_1"])

    def test_provider_tool_call_id_is_preserved(self):
        turn = Turn(sse(chat_call("poke_user", call_id="provider_call_id")), sse(chat_frame("answer")))
        initial, result = turn.bodies[-1]["messages"][-2:]
        self.assertEqual(initial["tool_calls"][0]["id"], "provider_call_id")
        self.assertEqual(result["tool_call_id"], "provider_call_id")

    def test_gemini_stream_collects_signature_without_index_and_returns_it_unmodified(self):
        frame = chat_call("poke_user", call_id="function-call-1")
        get_call(frame).pop("index")
        signature = {"google": {"thought_signature": "signature-a"}}
        get_call(frame)["extra_content"] = signature
        self.assertEqual(decode(frame)[0]["extra_content"], signature)
        turn = Turn(sse(frame), sse(chat_frame("done")), llm_model_id="gemini-3.5-flash")
        assistant = turn.bodies[-1]["messages"][-2]
        self.assertEqual(assistant["tool_calls"][0]["extra_content"], signature)
        self.assertNotIn("signature-a", str(turn.history))

    def test_deepseek_reasoning_is_returned_with_tool_result_follow_up(self):
        for model in ("DeepSeek-V4-Pro", "other"):
            frame = chat_call("poke_user", reasoning_content="provider-thought")
            turn = Turn(sse(frame), sse(chat_frame("answer")), llm_model_id=model, llm_enable_thinking=True)
            bot, result = turn.bodies[-1]["messages"][-2:]
            if model.startswith("DeepSeek"):
                self.assertEqual(bot["reasoning_content"], "provider-thought")
                self.assertNotIn("enable_thinking", turn.bodies[0])
            else:
                self.assertNotIn("reasoning_content", bot)
            self.assertEqual(result["role"], "tool")
            self.assertEqual(turn.last["content"], "answer")

    def test_user_facing_tool_features_require_tool_support_without_silent_retries(self):
        failure = plain({"error": {"message": "tools unsupported. private query"}}, 400)
        for options in ({}, {"llm_auto_continue_enabled": True}, {"mcp": "bundled"}):
            turn = Turn(failure, **options)
            self.assertEqual(len(turn.requests), 1)
            self.assertTrue(turn.bodies[0]["tools"])
            self.assertIn("不支持 Chat Completions 工具调用", turn.terminal["error"])
            self.assertNotIn("private", str(turn.events) + str(turn.terminal))

    def test_non_tool_bad_request_is_not_misreported_as_tool_unsupported(self):
        failure = {"message": "Unsupported parameter: enable_thinking private value"}
        turn = Turn(plain({"error": failure}, 400))
        self.assertIn("HTTP 400", turn.terminal["error"])
        self.assertNotIn("工具调用", turn.terminal["error"])
        self.assertNotIn("private value", turn.terminal["error"])

    def test_responses_tools_flatten_local_function_schemas(self):
        turn = Turn(sse({"type": "response.output_text.delta", "delta": "ok"}, completed()),
                    llm_api_mode="responses")
        functions = {f["name"]: f for f in turn.bodies[0]["tools"] if f["type"] == "function"}
        self.assertTrue({"create_alarm", "poke_user", "start_pomodoro"} <= set(functions))
        for function in functions.values():
            self.assertNotIn("function", function)
            self.assertEqual("object", function["parameters"]["type"])

    def test_function_call_events_are_collected(self):
        call = responses_call("web_search", "", call_id="call_1", id="fc_1")
        call["type"] = "response.output_item.added"
        fragments = [{"type": "response.function_call_arguments.delta", "item_id": "fc_1",
                      "output_index": 0, "delta": chunk} for chunk in ('{"query":"news', '"}')]
        result, = decode(call, *fragments, completed())
        self.assertEqual("call_1", result["id"])
        self.assertEqual("web_search", result["function"]["name"])
        self.assertEqual({"query": "news"}, json.loads(result["function"]["arguments"]))

    def test_malformed_sse_json_is_not_silently_ignored(self):
        for mode in ("chat", "responses"):
            turn = Turn((200, b'data: {"broken":\n\n'), llm_api_mode=mode)
            self.assertIn("Invalid JSON", turn.terminal["error"])
            self.assertFalse(turn.messages)

    def test_incomplete_tool_stream_is_rejected_before_execution(self):
        one = chat_call("poke_user")
        one["choices"][0].pop("finish_reason")
        two = dict(responses_call("poke_user", id="fc"), type="response.output_item.added")
        for mode, call in [("chat", one), ("responses", two)]:
            turn = Turn((200, f"data: {json.dumps(call)}\n".encode()), llm_api_mode=mode)
            self.assertIn("error", turn.terminal)
            self.assertFalse(any("poke" in e for e in turn.events))
            self.assertFalse(turn.messages)
            self.assertEqual(1, len(turn.requests))

    def test_tool_trace_records_arguments_results_and_failure_context(self):
        frame = chat_call("create_alarm", '{"time":"08:00","message":"test"}')
        turn = Turn(sse(frame), sse(chat_frame("ok")))
        trace, = turn.trace["tool_calls"]
        self.assertEqual(trace["name"], "create_alarm")
        self.assertEqual(json.loads(trace["arguments"]), {"time": "08:00", "message": "test"})
        self.assertEqual(trace["result"], turn.bodies[-1]["messages"][-1]["content"])
        failure = Turn(sse(frame), plain({"error": {"message": "secret"}}, 503))
        self.assertIn("create_alarm", failure.terminal["error"])
        self.assertIn("不会回滚", failure.terminal["error"])
        self.assertNotIn("secret", failure.terminal["error"])

    def test_streamed_function_call_drives_a_second_responses_request(self):
        call = responses_call("poke_user", call_id="call_1", id="fc_1")
        initial = dict(call, type="response.output_item.added", item=dict(call["item"], arguments=""))
        arguments = {"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 0,
                     "name": "poke_user", "arguments": "{}"}
        first = sse({"type": "response.created", "response": {"id": "resp_1"}}, initial, arguments,
                    completed(id="resp_1", output=[call["item"]], usage={"input_tokens": 10, "output_tokens": 2}))
        second = sse({"type": "response.output_text.delta", "delta": "answer"},
                     completed(id="resp_2", output=[], usage={"input_tokens": 4, "output_tokens": 1}))
        turn = Turn(first, second, llm_api_mode="responses")
        self.assertEqual(2, len(turn.requests))
        self.assertNotIn("previous_response_id", turn.bodies[0])
        self.assertEqual("resp_1", turn.bodies[1]["previous_response_id"])
        self.assertEqual(turn.bodies[1]["input"], [
            {"type": "function_call_output", "call_id": "call_1", "output": turn.trace["tool_calls"][0]["result"]},
        ])
        self.assertEqual(1, sum("poke" in e for e in turn.events))
        self.assertEqual(turn.last["content"], "answer")
        self.assertEqual(turn.trace["llm_usage"]["total_tokens"], 17)

    def test_responses_reports_tool_rejection_without_retrying(self):
        turn = Turn(plain({"error": {"message": "tools unsupported"}}, 400), llm_api_mode="responses")
        self.assertEqual([r[0] for r in turn.requests], ["/v1/responses"])
        self.assertIn("不支持 Responses 工具调用", turn.terminal["error"])


if __name__ == "__main__":
    unittest.main()
