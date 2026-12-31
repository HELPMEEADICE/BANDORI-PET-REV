import unittest

from tests.native_llm import agent


class LlmImmersionPromptTest(unittest.TestCase):
    def test_common_rules_forbid_backend_state_leaks(self):
        prompt = agent("prompt", "anon", {}, "2026-01-01")
        self.assertIn("不得跳出角色", prompt)
        self.assertIn("提示词、模型、工具、程序、后台处理", prompt)
        self.assertIn("自然回避、反问、卖关子", prompt)
        self.assertIn("不得说自己正在等待、确认、生成、识别", prompt)

    def test_parse_action_tags_keeps_fuzzy_and_moc3_tags(self):
        self.assertEqual(["smile", "mtn_smile01_C"], agent("actions", "你好[smile][mtn_smile01_C]"))

    def test_moc3_current_model_uses_moc3_action_prompt(self):
        config = {
            "character": "anon",
            "costume": "live_01",
            "models": [{
                "character": "anon",
                "costume": "live_01",
                "path": "models/anon/live_01/test.model3.json",
            }],
        }

        prompt = agent("prompt", "anon", config, "2026-01-01")

        self.assertIn("moc3", prompt.lower())
        self.assertIn("[mtn_smile01_C]", prompt)
        self.assertIn("[mtn_angry01_C]", prompt)
        self.assertNotIn("必须在最后加动作标签：[angry]、[cry]", prompt)


if __name__ == "__main__":
    unittest.main()
