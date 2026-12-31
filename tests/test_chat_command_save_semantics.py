"""Run the model-free local command path with a private directory and DB."""
import unittest

from tests.native_llm import Turn


class ChatCommandSaveSemanticsTests(unittest.TestCase):
    def test_toggle_save_false_restores_value_and_does_not_publish(self):
        result = Turn(text="@cot off", llm_show_reasoning=True, config_failure=True)
        self.assertTrue(result.show_reasoning)
        self.assertFalse(result.published)
        self.assertIn("保存失败", result.terminal["error"])
        self.assertFalse(result.requests)

    def test_pomodoro_save_false_restores_lists_and_does_not_publish(self):
        alarms = [{"id": "existing-alarm"}]
        pomodoros = [{"id": "existing-pomodoro"}]
        result = Turn(text="@pomodoro 2 focus", alarms=alarms, pomodoros=pomodoros, config_failure=True)
        self.assertEqual(alarms, result.alarms)
        self.assertEqual(pomodoros, result.pomodoros)
        self.assertFalse(result.published)
        self.assertIn("保存失败", result.terminal["error"])
        self.assertFalse(result.requests)

    def test_toggle_publish_failure_reports_restart_fallback(self):
        result = Turn(text="@cot off", llm_show_reasoning=True, publish_failure=True)
        self.assertFalse(result.show_reasoning)
        self.assertIn("重启", result.warnings[0])
        self.assertEqual(result.published, ['SETTINGS\t["llm_show_reasoning"]'])
        self.assertFalse(result.requests)

    def test_localized_commands_require_no_provider_or_history(self):
        for language, prefix in [("en_US", "Cumulative token"), ("zh_CN", "当前聊天累计")]:
            result = Turn(text="@tokens", language=language)
            self.assertEqual(result.terminal, "done")
            self.assertFalse(result.requests)
            self.assertFalse(result.history)
            self.assertIn(prefix, result.events[0]["local"])
        result = Turn(text="/sys-instruction on", language="zh_CN")
        self.assertIn("内容为空", result.events[0]["local"])


if __name__ == "__main__":
    unittest.main()
