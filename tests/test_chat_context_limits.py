import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from chat_window.chat_window import ChatWindow
from bandori_chat.compact_ai_window import CompactAIWindow
from bandori_core.config_manager import DEFAULTS, _normalize_llm_api_profile
from bandori_core.database_manager import DatabaseManager
from bandori_core.i18n_manager import current_language, set_language
from settings_window.pages.llm import LLMPageMixin
from bandori_llm.token_usage import history_message_query_limit, normalize_history_message_limit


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


def test_full_chat_refresh_requires_private_identity():
    from unittest.mock import Mock
    w = SimpleNamespace(_chat_user_key="u", _character="a", _conv_id=8, _is_group_chat=False,
                        _generation_busy=lambda:False, _load_messages=Mock(), _clear_message_widgets=Mock())
    w._active_edit_bubble = None
    w.screen_interaction = lambda: False
    w.flush_screen_history = lambda: ChatWindow.flush_screen_history(w)
    identity = dict(user_key="u",character="a",conv_id=8)
    for other in [dict(identity,user_key="v"),dict(identity,character="b"),dict(identity,conv_id=7)]:
        ChatWindow.refresh_screen_history(w,other)
    w._is_group_chat=True;ChatWindow.refresh_screen_history(w,identity)
    w._load_messages.assert_not_called()
    w._is_group_chat=False;ChatWindow.refresh_screen_history(w,identity)
    w._load_messages.assert_called_once();w._clear_message_widgets.assert_called_once()


def test_full_chat_busy_is_interaction_not_existence_or_background_content():
    from unittest.mock import Mock
    w = SimpleNamespace(isVisible=Mock(return_value=True),isMinimized=Mock(return_value=False),
                        isActiveWindow=Mock(return_value=False),_input=Mock(),_generation_busy=Mock(return_value=False),
                        _tts_active_workers={},_tts_playing_sequence=None,_tts_player=Mock())
    w._tts_translation_workers = {}
    w._tts_next_sequence = w._tts_next_play_sequence = 0
    w._active_edit_bubble = None
    w._input.hasFocus.return_value=True;w._tts_player.is_idle.return_value=True
    assert not ChatWindow.screen_interaction(w)
    w.isActiveWindow.return_value=True;assert ChatWindow.screen_interaction(w)
    w.isMinimized.return_value=True;assert not ChatWindow.screen_interaction(w)
    w._generation_busy.return_value=True;assert ChatWindow.screen_interaction(w)
    w._generation_busy.return_value=False;w._tts_player.is_idle.return_value=False
    assert ChatWindow.screen_interaction(w)


def test_translation_and_ordered_playback_defer_history_until_drained():
    from unittest.mock import Mock
    for switch in [True, False]:
        w = SimpleNamespace(isVisible=lambda: False, _active_edit_bubble=None, _generation_busy=lambda: False,
                            _tts_translation_workers={0: Mock()}, _tts_active_workers={}, _tts_next_sequence=1,
                            _tts_next_play_sequence=0, _tts_playing_sequence=None, _tts_player=Mock(),
                            _is_group_chat=False, _conv_id=7, _chat_user_key="u", _character="a",
                            _clear_message_widgets=Mock(), _load_messages=Mock())
        w._tts_player.is_idle.return_value = True
        w.screen_interaction = lambda: ChatWindow.screen_interaction(w)
        w.flush_screen_history = lambda: ChatWindow.flush_screen_history(w)
        ChatWindow.refresh_screen_history(w, dict(conv_id=7, character="a", user_key="u"))
        w._clear_message_widgets.assert_not_called()
        w._tts_translation_workers.clear()
        w.flush_screen_history()
        w._clear_message_widgets.assert_not_called()
        w._tts_next_play_sequence = 1
        if switch:
            w._conv_id = 8
        w.flush_screen_history()
        assert w._load_messages.call_count == w._clear_message_widgets.call_count == int(not switch)


def test_filtered_speech_does_not_leave_history_refresh_busy():
    from unittest.mock import Mock
    from bandori_audio.tts_common import TTSStreamText
    from bandori_audio.tts_manager import TTSTranslationWorker
    w = SimpleNamespace(isVisible=lambda: False, _active_edit_bubble=None, _generation_busy=lambda: False,
                        _tts_translation_workers={}, _tts_active_workers={}, _tts_next_sequence=0,
                        _tts_next_play_sequence=0, _tts_playing_sequence=None, _tts_player=Mock(),
                        _is_group_chat=False, _conv_id=7, _chat_user_key="u", _character="a",
                        _clear_message_widgets=Mock(), _load_messages=Mock(), _tts_enabled=lambda: True,
                        _tts_input=None, _tts_request_allowed=True, _tts_queue=[], _tts_audio_buffers={},
                        _tts_bubbles={}, _tts_characters={}, _tts_destinations={}, _tts_emotions={}, _tts_completed_sequences=set(),
                        _active_reply_stream=None, _current_bubble=None, _tts_should_translate=lambda: False,
                        _start_next_tts_request=lambda: None)
    for name in ("_flush_tts_text", "_queue_tts_request", "_clean_tts_payload", "_register_tts_sequence",
                 "_release_tts_audio_in_order", "screen_interaction", "flush_screen_history", "refresh_screen_history"):
        setattr(w, name, getattr(ChatWindow, name).__get__(w))
    w._tts_player.is_idle.return_value = True
    # Stream filtering precedes sentence flushing and the final queue filter.
    w._tts_text_buffer = ""
    w._tts_text_filter = TTSStreamText()
    w._can_stream_tts_input = lambda: False
    ChatWindow._enqueue_tts_text(w, ChatWindow._clean_tts_stream_text(w, "[s[mo[wave]tion]mile]"), "a")
    w._flush_tts_text("a")
    assert not w.screen_interaction() and not w._tts_queue
    w.refresh_screen_history(dict(conv_id=7, character="a", user_key="u"))
    w._load_messages.assert_called_once()
    w._tts_request_allowed = False
    w._queue_tts_request(w._register_tts_sequence("a", None), "not allowed", "a")
    assert not w.screen_interaction() and not w._tts_queue
    w._tts_request_allowed = True
    w._tts_generation = 1
    seq = w._register_tts_sequence("a", None)
    worker = TTSTranslationWorker(seq, 1, "[smile]", "a", {})
    w._tts_translation_workers[seq] = worker
    w.sender = lambda: worker
    worker.translated.connect(lambda *args: ChatWindow._on_tts_translation_ready(w, *args))
    worker.run()  # A filtered translation emits no text to enqueue.
    ChatWindow._on_tts_translation_finished(w)
    assert not w.screen_interaction() and not w._tts_queue
    w._tts_text_buffer = "next turn"
    w._flush_tts_text("a")
    assert w._tts_queue == [(w._tts_next_play_sequence, "next turn", "a")] and w.screen_interaction()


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

    @staticmethod
    def _empty_usage():
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "request_count": 0,
            "untracked_count": 0,
            "estimated": False,
        }

    @staticmethod
    def _empty_estimate():
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "request_count": 0,
            "estimated": False,
        }

    def test_full_chat_token_estimate_uses_configured_history_limit(self):
        captured = {}
        history = [
            {"role": "user", "content": f"message {index}"}
            for index in range(20)
        ]
        harness = SimpleNamespace(
            _is_group_chat=False,
            _db=SimpleNamespace(
                get_conversation_token_usage=lambda _conv_id: self._empty_usage(),
                get_messages=lambda _conv_id: history,
            ),
            _conv_id=1,
            _character="test",
            _cfg={"llm_chat_history_message_limit": 7},
            _last_user_text="",
            _build_messages_for_character=lambda _character, _attachments: [],
            _chat_message_content=lambda content, _attachments: content,
            _use_responses_api=lambda _api_url: False,
        )

        def fake_estimate(_history, *, input_overhead, history_limit):
            captured["history_limit"] = history_limit
            return self._empty_estimate()

        with (
            patch("chat_window.chat_window.tool_config_snapshot", return_value={}),
            patch("chat_window.chat_window.reminder_tools_enabled", return_value=False),
            patch("chat_window.chat_window.estimate_llm_request_tokens", return_value=1000),
            patch(
                "chat_window.chat_window.estimate_untracked_history_usage",
                side_effect=fake_estimate,
            ),
        ):
            stats = ChatWindow._current_token_usage_stats(harness)

        self.assertEqual(7, captured["history_limit"])
        self.assertEqual(7, stats["next_history_message_count"])
        self.assertEqual(7, stats["history_message_limit"])
        self.assertEqual(
            stats["next_input_tokens"],
            stats["next_history_tokens"] + stats["next_context_tokens"],
        )

    def test_compact_token_estimate_uses_configured_history_limit(self):
        captured = {}
        history = [
            {"role": "user", "content": f"message {index}"}
            for index in range(20)
        ]
        harness = SimpleNamespace(
            _db=SimpleNamespace(
                get_conversation_token_usage=lambda _conv_id: self._empty_usage(),
                get_messages=lambda _conv_id: history,
            ),
            _conv_id=1,
            _cfg={"llm_compact_history_message_limit": 0},
            _last_user_text="",
            _build_messages=lambda: [],
            _use_responses_api=lambda _api_url: False,
        )

        def fake_estimate(_history, *, input_overhead, history_limit):
            captured["history_limit"] = history_limit
            return self._empty_estimate()

        with (
            patch("bandori_chat.compact_ai_window.tool_config_snapshot", return_value={}),
            patch("bandori_chat.compact_ai_window.reminder_tools_enabled", return_value=False),
            patch("bandori_chat.compact_ai_window.estimate_llm_request_tokens", return_value=1000),
            patch(
                "bandori_chat.compact_ai_window.estimate_untracked_history_usage",
                side_effect=fake_estimate,
            ),
        ):
            stats = CompactAIWindow._current_token_usage_stats(harness)

        self.assertEqual(0, captured["history_limit"])
        self.assertEqual(20, stats["next_history_message_count"])
        self.assertEqual(0, stats["history_message_limit"])
        self.assertEqual(
            stats["next_input_tokens"],
            stats["next_history_tokens"] + stats["next_context_tokens"],
        )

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
