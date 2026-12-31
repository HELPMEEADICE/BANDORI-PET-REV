"""Actual tool calls, persistent transactions and host notifications on a private fixture."""
from datetime import datetime
import json
import unittest

from bandori_core.reminder_core import create_alarm
from tests.native_llm import Turn, chat_call, chat_frame, sse


def reminder(name, args, **fixture):
    return Turn(sse(chat_call(name, json.dumps(args))), sse(chat_frame("finished")), **fixture)


class LocalReminderToolSaveSemanticsTest(unittest.TestCase):
    def test_explicit_past_alarm_date_is_rejected(self):
        with self.assertRaises(ValueError):
            create_alarm(
                "09:00",
                date_text="2026-07-10",
                now=datetime(2026, 7, 12, 12, 0, 0),
            )
        result = reminder("create_alarm", {"time": "09:00", "date": "2000-01-01"})
        self.assertFalse(result.published)
        self.assertFalse(result.alarms)
        self.assertIn("失败", result.trace["tool_calls"][0]["result"])

    def test_create_alarm_save_failure_does_not_publish_or_report_success(self):
        result = reminder("create_alarm", {"time": "12:30", "description": "lunch"}, config_failure=True)
        self.assertFalse(result.published)
        self.assertFalse(result.alarms)
        message = result.trace["tool_calls"][0]["result"]
        self.assertIn("保存失败", message)
        self.assertNotIn("config.json", message)

    def test_start_pomodoro_save_failure_does_not_publish_or_report_success(self):
        result = reminder("start_pomodoro", {"repeat_count": 2, "description": "work"}, config_failure=True)
        self.assertFalse(result.published)
        self.assertFalse(result.pomodoros)
        self.assertIn("保存失败", result.trace["tool_calls"][0]["result"])

    def test_create_alarm_publish_failure_reports_restart_fallback(self):
        result = reminder("create_alarm", {"time": "12:30", "description": "private"}, publish_failure=True)
        self.assertEqual(result.published, ['SETTINGS\t["alarms"]'])
        self.assertEqual(result.alarms[0]["description"], "private")
        self.assertIn("重启", result.warnings[0])

    def test_pomodoro_and_desktop_toggles_signal_keys_only(self):
        result = reminder("start_pomodoro", {"repeat_count": 2, "description": "private"})
        self.assertEqual(result.published, ['SETTINGS\t["pomodoros"]'])
        self.assertEqual(result.pomodoros[0]["repeat_count"], 2)
        for command, field in [
            ("@web on", "llm_web_search_enabled"),
            ("/cot off", "llm_show_reasoning"),
            ("/sys-instruction on", "llm_custom_system_prompt_enabled"),
        ]:
            with self.subTest(command=command):
                result = Turn(text=command)
                self.assertEqual(result.published, [f'SETTINGS\t["{field}"]'])
                self.assertFalse(result.requests)


if __name__ == "__main__":
    unittest.main()
