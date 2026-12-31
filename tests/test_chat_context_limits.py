import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from bandori_core.config_manager import DEFAULTS, _normalize_llm_api_profile
from bandori_core.database_manager import DatabaseManager
from bandori_core.i18n_manager import current_language, set_language
from settings_window.pages.llm import LLMPageMixin
from tests.native_usage import estimate_messages_tokens, estimate_untracked_history_usage
from bandori_llm.token_usage import (
    history_message_query_limit,
    normalize_history_message_limit,
)


class _LLMPageHarness(LLMPageMixin, QWidget):
    def __init__(self):
        super().__init__()
        self._cfg = None
        self._theme_widgets = []
        self._avatar_color_btns = []

    def _make_theme_widget(self, widget):
        return widget

    def _connect_theme_changed(self, _callback):
        pass


class ChatContextLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_defaults_preserve_existing_context_sizes(self):
        self.assertEqual(DEFAULTS["llm_chat_history_message_limit"], 40)
        self.assertEqual(DEFAULTS["llm_compact_history_message_limit"], 12)

    def test_profile_context_limits_are_preserved_and_clamped(self):
        profile = _normalize_llm_api_profile({
            "name": "test",
            "llm_web_fetch_enabled": True,
            "llm_auto_continue_enabled": True,
            "llm_auto_continue_max_turns": 99,
            "llm_chat_history_message_limit": 80,
            "llm_compact_history_message_limit": 1,
            "llm_cross_chat_history_enabled": False,
        })

        self.assertTrue(profile["llm_web_fetch_enabled"])
        self.assertTrue(profile["llm_auto_continue_enabled"])
        self.assertEqual(profile["llm_auto_continue_max_turns"], 20)
        self.assertEqual(profile["llm_chat_history_message_limit"], 80)
        self.assertEqual(profile["llm_compact_history_message_limit"], 2)
        self.assertFalse(profile["llm_cross_chat_history_enabled"])

        unlimited_profile = _normalize_llm_api_profile({
            "name": "unlimited",
            "llm_chat_history_message_limit": 0,
            "llm_compact_history_message_limit": 0,
        })
        self.assertEqual(unlimited_profile["llm_chat_history_message_limit"], 0)
        self.assertEqual(unlimited_profile["llm_compact_history_message_limit"], 0)

    def test_invalid_runtime_limits_fall_back_to_defaults(self):
        self.assertEqual(normalize_history_message_limit("bad", 40), 40)
        self.assertEqual(normalize_history_message_limit(None, 12), 12)

    def test_unlimited_query_loads_more_than_slider_numeric_maximum(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(os.path.join(temp_dir, "history.db"))
            conversation_id = db.create_conversation("test")
            for index in range(105):
                db.add_message(conversation_id, "user", f"message {index}")

            messages = db.get_messages(
                conversation_id,
                limit=history_message_query_limit(0, 40),
            )
            db.close()

        self.assertEqual(105, len(messages))
        self.assertEqual("message 0", messages[0]["content"])
        self.assertEqual("message 104", messages[-1]["content"])

    def test_profile_controls_rolling_and_unlimited_usage_estimates(self):
        profile = _normalize_llm_api_profile({
            "name": "test",
            "llm_chat_history_message_limit": 7,
            "llm_compact_history_message_limit": 0,
        })
        history = [{"role": "user", "content": f"message {index}"} for index in range(20)]
        messages = history + [{"role": "assistant", "content": "answer"}]
        for key, expected in (
            ("llm_chat_history_message_limit", history[-7:]),
            ("llm_compact_history_message_limit", history),
        ):
            with self.subTest(key=key):
                stats = estimate_untracked_history_usage(
                    messages, input_overhead=1000, history_limit=profile[key],
                )
                self.assertEqual(1000 + estimate_messages_tokens(expected), stats["input_tokens"])
                self.assertEqual(stats["input_tokens"] + stats["output_tokens"], stats["total_tokens"])

    def test_llm_context_sliders_fit_localized_page(self):
        previous_language = current_language()
        try:
            for language in ("zh_CN", "zh_TW", "en_US", "ja"):
                with self.subTest(language=language):
                    set_language(language)
                    harness = _LLMPageHarness()
                    page = harness._build_llm_page()
                    scroll = QScrollArea()
                    scroll.setWidgetResizable(True)
                    scroll.setHorizontalScrollBarPolicy(
                        Qt.ScrollBarPolicy.ScrollBarAsNeeded
                    )
                    scroll.setWidget(page)
                    scroll.resize(900, 700)
                    scroll.show()
                    self.app.processEvents()

                    self.assertEqual(0, scroll.horizontalScrollBar().maximum())
                    self.assertEqual(40, harness._llm_chat_history_message_limit.value())
                    self.assertEqual(12, harness._llm_compact_history_message_limit.value())
                    harness._llm_chat_history_message_limit.setValue(65)
                    self.assertEqual(
                        "65",
                        harness._llm_chat_history_message_limit_value.text(),
                    )
                    harness._llm_chat_history_message_limit.setValue(101)
                    self.assertNotEqual(
                        "101",
                        harness._llm_chat_history_message_limit_value.text(),
                    )

                    scroll.close()
                    harness.close()
        finally:
            set_language(previous_language)


if __name__ == "__main__":
    unittest.main()
