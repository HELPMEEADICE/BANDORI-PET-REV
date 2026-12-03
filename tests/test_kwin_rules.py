import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wayland import kwin_rules
from wayland.kwin_rules import RULE_FILE, RULE_ID


RULE = (Path(__file__).resolve().parents[1] / "installer/linux/wayland" / RULE_FILE).read_text(
    encoding="utf-8"
)


class KWinRulesTest(unittest.TestCase):
    def test_modern_repair_and_remove_preserve_other_groups(self):
        general = "[General]\r\nOrder=my-rule\r\n\r\n"
        other = "# user's rule\r\n[my-rule]\r\nDescription=Editor\r\n"
        added = kwin_rules._update(general + other, RULE, legacy_ids=None)
        self.assertTrue(added.startswith(general + other))
        self.assertEqual(added, kwin_rules._update(added, RULE, legacy_ids=None))
        self.assertEqual(general + other, kwin_rules._update(added, "", legacy_ids=None))

        broken = general + f"[{RULE_ID}]\r\nacceptfocus=true\r\n" + other
        repaired = kwin_rules._update(broken, RULE, legacy_ids=None)
        self.assertIn("acceptfocus=false\r\n", repaired)
        self.assertEqual(general + other, kwin_rules._update(repaired, "", legacy_ids=None))

    def test_legacy_index_preserves_order_and_count(self):
        other = "[b]\nDescription=First\n[a]\nDescription=Second\n"
        original = "[General]\nrules=b,a\ncount=2\n" + other
        installed = kwin_rules._update(original, RULE, legacy_ids=["b", "a"])
        self.assertIn(f"rules=b,a,{RULE_ID}\ncount=3\n", installed)
        ids = ["b", "a", RULE_ID]
        self.assertEqual(installed, kwin_rules._update(installed, RULE, legacy_ids=ids))
        self.assertEqual(original, kwin_rules._update(installed, "", legacy_ids=ids))

    def test_detects_current_legacy_and_count_only_indexes(self):
        with (
            patch.object(kwin_rules, "_read_index", return_value=r"custom\,group,2"),
            patch.object(kwin_rules.subprocess, "run") as command,
        ):
            ids = kwin_rules._legacy_index()
            self.assertEqual([r"custom\,group", "2"], ids)
            self.assertIn(r"rules=custom\\,group,2,", kwin_rules._update("", RULE, legacy_ids=ids))
            command.assert_not_called()
        for version, expected in (("6.7.1", ["1", "2"]), ("6.8.3", None)):
            with (
                self.subTest(version=version),
                patch.object(kwin_rules, "_read_index", side_effect=["", "2"]),
                patch.object(kwin_rules.subprocess, "run", return_value=SimpleNamespace(stdout=version)),
            ):
                self.assertEqual(expected, kwin_rules._legacy_index())

    def test_only_passive_titles_match(self):
        # KConfig decodes escaped backslashes before KWin compiles the regexp.
        pattern = re.search(r"^title=(.+)$", RULE, re.MULTILINE)[1].replace("\\\\", "\\")
        token = "deadbeef" * 4
        self.assertRegex(f"Kasumi [bandoripet-native:p42:{token}]", pattern)
        self.assertRegex(f"BandoriPet [bandoripet:p43:{token}:abc:radial_overlay]", pattern)
        self.assertNotRegex(f"BandoriPet [bandoripet:p43:{token}:abc:ai_panel]", pattern)
        self.assertNotRegex("BandoriPet Settings", pattern)
