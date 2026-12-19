import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QObject

from bandori_core.native_chat import Child, RustChatRuntime


class ChatReopenTest(unittest.TestCase):
    def test_opening_running_chat_focuses_requested_character_without_relaunch(self):
        services = QObject()
        runtime = RustChatRuntime(services, Mock(shutting_down=False))
        with patch.object(Child, "start") as start:
            runtime.open_chat(["--headless"])
            child = runtime.chat
            child.post = Mock()
            runtime.open_chat(["--headless"])
            child.post.assert_not_called()
            runtime.open_chat(["--start-private-chat"], focus="rana")
            child.post.assert_called_once_with(kind="focus", character="rana")
            runtime.open_chat([])
            child.post.assert_called_with(kind="focus", character="")
            start.assert_called_once_with(["--headless"])

    def test_reopening_after_shutdown_does_not_reuse_retired_child(self):
        services = QObject()
        runtime = RustChatRuntime(services, Mock(shutting_down=False))
        with patch.object(Child, "start") as start:
            runtime.open_chat([])
            previous = runtime.chat
            previous.retired = True
            runtime.open_chat([])
            self.assertIsNot(previous, runtime.chat)
            self.assertEqual(2, start.call_count)
            previous.finished(previous.process)
            self.assertIsNotNone(runtime.chat)

    def test_main_reopening_running_settings_broadcasts_focus(self):
        source = Path("main.py").read_text(encoding="utf-8")
        self.assertIn('broadcast_ipc_line("FOCUS_SETTINGS")', source)
        self.assertIn('broadcast_ipc_line(f"SHOW_COSTUMES\\t{costume_character}")', source)

    def test_settings_process_focuses_existing_window_requests(self):
        source = Path("settings_process.py").read_text(encoding="utf-8")
        self.assertIn('elif line == "FOCUS_SETTINGS":', source)
        self.assertIn('window.show_costume_picker(character)\n                bring_window_to_front()', source)


if __name__ == "__main__":
    unittest.main()
