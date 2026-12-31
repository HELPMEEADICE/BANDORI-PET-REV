import os
import subprocess
import unittest
from unittest.mock import MagicMock, patch

import bandori_core.startup_manager as startup_manager


class StartupManagerTests(unittest.TestCase):
    def test_source_startup_command_launches_the_rust_owner_with_quoted_path(self):
        base_dir = r"C:\repo with spaces\BandoriPet"
        program = base_dir + r"\native\pet_backend\target\release\BandoriPet.exe"
        with (
            patch.object(startup_manager, "app_base_dir", return_value=base_dir),
            patch.object(startup_manager, "host_program", return_value=program) as resolve,
        ):
            command = startup_manager.startup_command()
        resolve.assert_called_once_with(base_dir)
        self.assertEqual(command, subprocess.list2cmdline([program]))

    def test_stale_command_is_not_reported_as_enabled(self):
        with (
            patch.object(
                startup_manager,
                "current_startup_command",
                return_value=r"C:\old\BandoriPet.exe",
            ),
            patch.object(
                startup_manager,
                "startup_command",
                return_value=r"C:\repo\BandoriPet.exe",
            ),
        ):
            self.assertFalse(startup_manager.is_startup_enabled())

    def test_managed_settings_use_only_the_host_snapshot(self):
        with patch.object(startup_manager, "_winreg", side_effect=AssertionError("no registry access")):
            for value in ("0", "1"):
                with patch.dict(os.environ, BANDORI_STARTUP_ENABLED=value):
                    self.assertEqual(startup_manager.is_startup_enabled(), value == "1")
                    self.assertEqual(startup_manager.current_startup_command(), "")
                    with self.assertRaisesRegex(RuntimeError, "managed"):
                        startup_manager.set_startup_enabled(True)

    def test_offline_edits_do_not_remove_or_replace_a_custom_command(self):
        registry = MagicMock(KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1)
        expected = r'"C:\用户 路径\BandoriPet.exe"'
        with (
            patch.object(startup_manager, "_winreg", return_value=registry),
            patch.object(startup_manager.sys, "platform", "win32"),
            patch.dict(os.environ, BANDORI_STARTUP_ENABLED=""),
            patch.object(startup_manager, "startup_command", return_value=expected),
        ):
            for value in [(expected + " --manual", 1), (r"C:\other\BandoriPet.exe", 1), (expected, 2)]:
                registry.QueryValueEx.return_value = value
                startup_manager.set_startup_enabled(False)
                with self.assertRaises(FileExistsError):
                    startup_manager.set_startup_enabled(True)
            registry.DeleteValue.assert_not_called()
            registry.SetValueEx.assert_not_called()
            registry.QueryValueEx.return_value = (expected, 1)
            startup_manager.set_startup_enabled(False)
            registry.DeleteValue.assert_called_once()
            registry.QueryValueEx.side_effect = FileNotFoundError
            startup_manager.set_startup_enabled(False)
            registry.SetValueEx.assert_not_called()
            startup_manager.set_startup_enabled(True)
            registry.SetValueEx.assert_called_once()
            self.assertEqual(registry.SetValueEx.call_args.args[-1], expected)


if __name__ == "__main__":
    unittest.main()
