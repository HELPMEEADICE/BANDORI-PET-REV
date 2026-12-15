import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from chat_window.message_bubble import MessageBubble
from chat_window.chat_window import ChatWindow


class MessageBubbleEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_saved_message_exposes_actions_and_inline_edit_controls(self):
        bubble = MessageBubble("original", "user", message_id=7)
        self.assertEqual(3, len(bubble._message_context_actions()))
        saved = []
        bubble.edit_saved.connect(lambda source, text: saved.append((source.message_id(), text)))

        bubble.start_edit()
        self.assertTrue(bubble._editing)
        bubble._edit_text.setPlainText("edited")
        bubble._confirm_edit()
        self.assertEqual([(7, "edited")], saved)

        bubble.finish_edit("edited")
        self.assertFalse(bubble._editing)
        self.assertEqual("edited", bubble._label.text())

    def test_late_screen_history_preserves_editor_then_refreshes_only_same_chat(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        identity = dict(character="a", user_key="u", conv_id=1)
        for switch in (False, True):
            bubble = MessageBubble("original", "user", message_id=7)
            w = SimpleNamespace(_active_edit_bubble=bubble, _chat_user_key="u", _character="a", _conv_id=1,
                                _is_group_chat=False, _tts_active_workers={}, _tts_playing_sequence=None,
                                _tts_translation_workers={}, _tts_next_play_sequence=0, _tts_next_sequence=0,
                                _input=Mock(), _generation_busy=lambda: False, _tts_player=Mock(),
                                isVisible=lambda: True, isMinimized=lambda: False, isActiveWindow=lambda: True,
                                _clear_message_widgets=bubble.cancel_edit, _load_messages=Mock())
            w._input.hasFocus.return_value = False
            w._tts_player.is_idle.return_value = True
            w.screen_interaction = lambda: ChatWindow.screen_interaction(w)
            w.flush_screen_history = lambda: ChatWindow.flush_screen_history(w)
            bubble.start_edit()
            bubble._edit_text.setPlainText("in progress")
            self.assertTrue(w.screen_interaction())
            ChatWindow.refresh_screen_history(w, identity)
            ChatWindow.refresh_screen_history(w, dict(identity, user_key="other"))
            self.assertTrue(bubble._editing)
            self.assertEqual(bubble._edit_text.toPlainText(), "in progress")
            w._load_messages.assert_not_called()
            bubble.finish_edit("in progress")
            w._active_edit_bubble = None
            if switch:
                w._conv_id = 2
            w.flush_screen_history()
            self.assertEqual(w._load_messages.call_count, int(not switch))

    def test_unsaved_or_streaming_message_has_no_mutation_actions(self):
        bubble = MessageBubble("draft", "assistant")
        self.assertEqual([], bubble._message_context_actions())
        bubble.set_message_id(8)
        bubble.set_streaming(True)
        self.assertEqual([], bubble._message_context_actions())

    def test_starting_another_editor_cancels_and_restores_the_previous_one(self):
        class EditCoordinator:
            _active_edit_bubble = None
            _on_message_edit_started = ChatWindow._on_message_edit_started
            _on_message_edit_closed = ChatWindow._on_message_edit_closed

        coordinator = EditCoordinator()
        first = MessageBubble("first original", "user", message_id=1)
        second = MessageBubble("second original", "assistant", message_id=2)
        for bubble in (first, second):
            bubble.edit_started.connect(coordinator._on_message_edit_started)
            bubble.edit_closed.connect(coordinator._on_message_edit_closed)

        first.start_edit()
        first._edit_text.setPlainText("unsaved change")
        second.start_edit()

        self.assertFalse(first._editing)
        self.assertEqual("first original", first._label.text())
        self.assertTrue(second._editing)
        self.assertIs(second, coordinator._active_edit_bubble)


if __name__ == "__main__":
    unittest.main()
