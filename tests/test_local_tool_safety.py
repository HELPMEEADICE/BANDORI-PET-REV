"""Probe real model/tool exchange with inert fixtures only.

Private network checks, charset handling and bounded gzip decoding live in
chat-services::web::tests. The computer device and request-scoped authorization
cases use the native mock device in chat-services::computer and tests::screen.
"""
import unittest

from bandori_tools.tool_arguments import parse_tool_arguments
from tests.native_llm import Turn, chat_frame, chat_call, sse


class LocalToolSafetyTests(unittest.TestCase):
    def test_web_search_prefetch_is_disabled_in_favor_of_explicit_tool_calls(self):
        for text in ["search latest news", "今天天气"]:
            result = Turn(sse(chat_frame("local response")), text=text)
            self.assertEqual(result.last["content"], "local response")
            self.assertEqual(len(result.requests), 1)
            self.assertFalse(any(m["role"] == "tool" for m in result.bodies[0]["messages"]))

    def test_invalid_json_never_reaches_side_effecting_tool_handlers(self):
        for name in ["create_alarm", "start_pomodoro", "web_search", "computer_click", "mcp__server__tool"]:
            with self.subTest(tool=name):
                turn = Turn(sse(chat_call(name, '{"time":')), sse(chat_frame("done")))
                self.assertFalse(turn.published)
                self.assertFalse(turn.alarms)
                self.assertFalse(turn.pomodoros)
                self.assertNotIn("poke", {k for event in turn.events for k in event})
                self.assertEqual(len(turn.requests), 1)
                self.assertEqual(turn.terminal, {"error": "Invalid tool call arguments"})

    def test_non_object_tool_arguments_are_rejected(self):
        for value in ('["value"]', '42', 'null'):
            with self.subTest(value=value):
                turn = Turn(sse(chat_call("poke_user", value)), sse(chat_frame("done")))
                self.assertFalse(any("poke" in e for e in turn.events))
                self.assertEqual(len(turn.requests), 1)
                self.assertEqual(turn.terminal, {"error": "Invalid tool call arguments"})

    def test_valid_json_object_is_dispatched_as_parsed_arguments(self):
        turn = Turn(sse(chat_call("poke_user", '{"message":"一颗糖"}')), sse(chat_frame("done")))
        self.assertIn({"poke": ["a", "一颗糖"]}, turn.events)
        self.assertIn("已戳", turn.bodies[1]["messages"][-1]["content"])

    def test_remote_companion_has_no_desktop_tool_authority(self):
        for name in ["poke_user", "create_alarm", "continue_conversation", "computer_click",
                     "mcp__server__tool", "plugin_command"]:
            with self.subTest(tool=name):
                turn = Turn(sse(chat_call(name, '{"time":"12:30"}')), remote=True)
                self.assertNotIn("tools", turn.bodies[0])
                self.assertFalse(any("poke" in e for e in turn.events))
                self.assertFalse(turn.alarms)
                self.assertFalse(turn.published)
                self.assertNotEqual(turn.terminal, "done")

    def test_tool_argument_normalizer_is_shared_and_preserves_fallbacks(self):
        self.assertEqual({"value": 1}, parse_tool_arguments('{"value":1}'))
        self.assertEqual({}, parse_tool_arguments("{broken"))
        self.assertEqual({"query": "raw text"}, parse_tool_arguments("raw text", "query"))
        self.assertEqual({}, parse_tool_arguments(["not", "an", "object"]))


if __name__ == "__main__":
    unittest.main()
