import subprocess
import unittest
from unittest.mock import patch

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

    def test_repair_rewrites_an_existing_stale_command(self):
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
            patch.object(startup_manager, "set_startup_enabled") as set_enabled,
        ):
            repaired = startup_manager.repair_startup_command()

        self.assertTrue(repaired)
        set_enabled.assert_called_once_with(True)

    def test_repair_does_not_enable_a_missing_startup_entry(self):
        with (
            patch.object(startup_manager, "current_startup_command", return_value=""),
            patch.object(startup_manager, "set_startup_enabled") as set_enabled,
        ):
            repaired = startup_manager.repair_startup_command()

        self.assertFalse(repaired)
        set_enabled.assert_not_called()


if __name__ == "__main__":
    unittest.main()
