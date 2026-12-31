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


def test_focus_on_closing_chat_is_reissued_after_the_os_lock_is_released(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), plans=("chat.focus-ack", "chat.slow")) as h:
        h.pet()
        h.call("chat.open")
        first = h.child("chat")
        h.write(first, json.dumps(dict(kind="closing", exiting=True)))
        h.until(lambda s: any(c["pid"] == first and c["retired"] for c in s["children"]))
        h.call("chat.open", character="anon")
        h.call("chat.open", character="rana")
        second = h.child("chat", different=first)
        assert not h.children[first].is_running()
        assert len([c for c in h.status()["children"] if c["kind"] == "chat"]) == 1
        args = h.start(second)["args"]
        assert args[args.index("--character") + 1] == "rana" and "--start-private-chat" in args
        assert not h.recorded(first, "stdin", '{"kind":"focus"')


def test_late_focus_receipt_cannot_erase_an_unpresented_newer_request(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), plans=("chat.focus-ack",)) as h:
        h.pet()
        h.call("chat.open")
        first = h.child("chat")
        h.call("chat.open", character="anon")
        h.call("chat.open", character="rana")
        left, right = [json.loads(h.wait_line(first, "stdin", '{"kind":"focus"', i)) for i in (1, 2)]
        assert right["seq"] > left["seq"] > 0
        h.write(first, json.dumps(dict(kind="focused", seq=left["seq"])),
                json.dumps(dict(kind="closing", exiting=True, seq=left["seq"])), dict(op="exit"))
        second = h.child("chat", different=first)
        args = h.start(second)["args"]
        assert args[args.index("--character") + 1] == "rana"
        h.call("chat.open")
        seq = json.loads(h.wait_line(second, "stdin", '{"kind":"focus"'))["seq"]
        assert seq > right["seq"]
        h.write(second, json.dumps(dict(kind="closing", exiting=True, seq=seq)), dict(op="exit"))
        h.until(lambda s: all(c["pid"] != second for c in s["children"]))
        assert all(c["kind"] != "chat" for c in h.status()["children"])


def test_companion_hide_replays_only_an_unconfirmed_focus_to_the_same_process(tmp_path):
    with running(tmp_path, plans=("chat.focus-ack",), config={"companion_enabled": True}) as h:
        h.pet()
        first = h.child("chat")
        h.call("chat.open", character="anon")
        initial = json.loads(h.wait_line(first, "stdin", '{"kind":"focus"'))
        h.write(first, json.dumps(dict(kind="closing", exiting=False)))
        retry = json.loads(h.wait_line(first, "stdin", '{"kind":"focus"', 2))
        assert retry["seq"] > initial["seq"] and retry["character"] == "anon"
        h.write(first, json.dumps(dict(kind="focused", seq=retry["seq"])),
                json.dumps(dict(kind="closing", exiting=False)), dict(op="exit"))
        h.until(lambda s: all(c["pid"] != first for c in s["children"]))
        assert all(c["kind"] != "chat" for c in h.status()["children"])
        assert len(h.recorded(first, "stdin", '{"kind":"focus"')) == 2
