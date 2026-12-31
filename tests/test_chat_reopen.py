import json
from pathlib import Path
import tempfile
import unittest

from tests.native_runtime import running


class ChatReopenTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        scope = running(Path(tmp.name) / "窗口 reopen")
        self.host = scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.host.pet()

    def test_opening_running_chat_focuses_requested_character_without_relaunch(self):
        h = self.host
        h.call("chat.open")
        pid = h.child("chat")
        self.assertIn("--chat", h.start(pid)["args"])
        h.call("chat.open", character="rana")
        h.call("chat.open")
        h.wait_line(pid, "stdin", '{"kind":"focus"', 2)
        self.assertEqual(pid, h.child("chat"))
        frames = [json.loads(raw) for raw in h.logs(pid, "stdin")]
        self.assertEqual([f["character"] for f in frames if f["kind"] == "focus"], ["rana", ""])

    def test_reopening_after_shutdown_does_not_reuse_retired_child(self):
        h = self.host
        h.call("chat.open")
        pid = h.child("chat")
        h.write(pid, dict(op="exit"))
        h.until(lambda s: all(c["pid"] != pid for c in s["children"]))
        h.call("chat.open")
        new = h.child("chat")
        self.assertNotEqual(new, pid)
        self.assertFalse(h.children[pid].is_running())
        h.call("chat.open", character="anon")
        self.assertEqual(json.loads(h.wait_line(new, "stdin", '{"kind":"focus"'))["character"], "anon")

    def test_main_reopening_running_settings_broadcasts_focus(self):
        h = self.host
        h.call("settings.open")
        pid = h.child("settings")
        h.call("settings.open")
        h.call("settings.open", character="rana")
        self.assertEqual(h.wait_line(pid, "control", "FOCUS_SETTINGS"), "FOCUS_SETTINGS")
        self.assertEqual(h.wait_line(pid, "control", "SHOW_COSTUMES"), "SHOW_COSTUMES\trana")
        self.assertEqual(pid, h.child("settings"))

    def test_settings_process_focuses_existing_window_requests(self):
        source = Path("settings_process.py").read_text(encoding="utf-8")
        self.assertIn('elif line == "FOCUS_SETTINGS":', source)
        self.assertIn('window.show_costume_picker(character)\n                bring_window_to_front()', source)


if __name__ == "__main__":
    unittest.main()
