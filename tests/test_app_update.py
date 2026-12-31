import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import bandori_core.app_update as app_update


def _asset(name: str) -> dict:
    return {
        "name": name,
        "size": 10,
        "browser_download_url": f"https://example.invalid/{name}",
    }


class AppUpdateTests(unittest.TestCase):
    def test_update_helpers_refuse_file_collisions_and_noncanonical_checksums(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "existing.ps1"
            path.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                app_update._write_new_helper(path, "unrelated")
            self.assertEqual(path.read_bytes(), b"keep")
        for untrusted in ("", "f" * 63, "f" * 64 + "\n", "f" * 63 + "'"):
            with self.assertRaises(ValueError):
                app_update._script_checksum(untrusted)

    def test_update_workspace_rejects_redirection_before_creating_any_script(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
            patch.object(Path, "lstat", return_value=MagicMock(st_mode=0o120777, st_file_attributes=0x400)),
        ):
            with self.assertRaisesRegex(RuntimeError, "redirected"):
                app_update._write_update_script("apply-portable", "fixture")
            self.assertFalse(any(Path(temp_dir).rglob("*.ps1")))

    def test_detached_installers_recheck_checksum_before_process_or_install_actions(self):
        for launcher in (app_update._launch_msi_updater, app_update._launch_inno_updater):
            with (
                tempfile.TemporaryDirectory() as temp_dir,
                patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
                patch.object(app_update, "app_base_dir", return_value=Path(temp_dir)),
                patch.object(app_update, "_launch_powershell_script") as launch,
            ):
                launcher(Path(temp_dir) / "test-installer", "a" * 64)
                helper = launch.call_args.args[0].read_text(encoding="utf-8-sig")
                self.assertIn("a" * 64, helper)
                check = helper.index("Assert-BandoriReleaseChecksum $installer")
                self.assertIn("[Security.Cryptography.SHA256]::Create()", helper)
                self.assertLess(check, helper.index("Get-Process"))
                self.assertLess(check, helper.index("Start-Process"))

    def test_installer_launch_is_separate_from_managed_pipes_and_component_secrets(self):
        for managed in (False, True):
            with (
                self.subTest(managed=managed),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(app_update.tempfile, "gettempdir", return_value=tmp),
                patch.object(app_update.sys, "platform", "win32"),
                patch.object(app_update.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, create=True),
                patch.object(app_update.subprocess, "Popen") as popen,
                patch.dict(os.environ, {
                    "SystemRoot": str(Path(tmp) / "windows"),
                    "BANDORI_RUNTIME_API": "1" if managed else "",
                    "BANDORI_PET_MAIN_PID": "123",
                    "BANDORI_PET_IPC_SERVER_NAME": "private-session",
                    "BANDORI_PET_DATA_DIR": str(tmp),
                    "BANDORI_PLUGIN_RPC_TOKEN": "fixture",
                    "BANDORI_PLUGIN_COMPONENT_TOKEN": "fixture",
                    "TEST_API_KEY": "fixture",
                }),
            ):
                script = app_update._write_update_script("apply-portable", "Write-Output 'fixture'")
                app_update._launch_powershell_script(script)
                popen.assert_called_once()
                options = popen.call_args.kwargs
                self.assertEqual(bool(options.get("creationflags", 0) & 0x01000000), managed)
                self.assertEqual(options["env"]["BANDORI_PET_DATA_DIR"], tmp)
                for key in ("BANDORI_PLUGIN_RPC_TOKEN", "BANDORI_PLUGIN_COMPONENT_TOKEN", "BANDORI_RUNTIME_API",
                            "BANDORI_PET_MAIN_PID", "BANDORI_PET_IPC_SERVER_NAME", "TEST_API_KEY"):
                    self.assertNotIn(key, options["env"])
                for stream in ("stdin", "stdout", "stderr"):
                    self.assertEqual(options[stream], subprocess.DEVNULL)
                outside = Path(tmp) / script.name
                outside.write_text("Write-Output 'outside'", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "Unexpected updater"):
                    app_update._launch_powershell_script(outside)
                popen.assert_called_once()

    def test_linux_published_portable_package_can_be_selected_and_verified_offline(self):
        from installer.package_release import installer_names
        for arch in ("x86_64", "aarch64"):
            assets = [_asset(name) for name in installer_names("linux", arch, "4.0.0")]
            assets.append(_asset(f"SHA256SUMS-linux-{arch}.txt"))
            release = {"tag_name": "v4.0.0", "assets": assets}
            expected = f"BandoriPet-4.0.0-linux-{arch}.zip"
            checksum = ("f" * 64 + f"  {expected}\n").encode()
            with (
                self.subTest(arch=arch),
                patch.object(app_update, "APP_VERSION", "3.3.0"),
                patch.object(app_update.sys, "platform", "linux"),
                patch.object(app_update.platform, "machine", return_value=arch),
                patch.object(app_update, "_fetch_latest_release", return_value=release),
                patch.object(app_update, "_open_url", return_value=io.BytesIO(checksum)) as fetch,
            ):
                info = app_update._check_release_update("linux_portable")
                self.assertTrue(info.can_update)
                self.assertEqual(info.action, "install_linux")
                self.assertEqual(info.asset_sha256, "f" * 64)
                self.assertEqual(info.asset_name, expected)
                self.assertEqual(fetch.call_args.args[0].full_url, assets[-1]["browser_download_url"])

    def test_update_layout_rejects_links_and_nonportable_paths_before_extraction(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            package = Path(temp_dir) / "update.zip"
            link = zipfile.ZipInfo("release/link")
            link.external_attr = 0o120777 << 16
            for name in ("../outside/", "release/dir/../other", "data.db.", "folder:extra", link):
                with self.subTest(name=name):
                    with zipfile.ZipFile(package, "w") as archive:
                        archive.writestr(name, "synthetic")
                    with self.assertRaisesRegex(RuntimeError, "Unsafe path"):
                        app_update._portable_archive_layout(package)

    def test_unicode_update_script_is_readable_by_windows_powershell(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
        ):
            text = "Write-Output '测试 安装'"
            script = app_update._write_update_script("test", text)
            self.assertTrue(script.read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertEqual(script.read_text(encoding="utf-8-sig"), text)

    def test_windows_release_packages_select_the_native_architecture(self):
        for channel, suffix64, suffixarm in (
            ("portable", "win-x86_64.zip", "win-arm64.zip"),
            ("msi", "win-x86_64.msi", "win-arm64.msi"),
            ("inno", "win-x86_64-setup.exe", "win-arm64-setup.exe"),
            ("portable", "win64.zip", "winarm64.zip"),
            ("msi", "win64.msi", "winarm64.msi"),
            ("inno", "winamd64-setup.exe", "winarm64-setup.exe"),
        ):
            x64 = _asset(f"BandoriPet-3.2.1-{suffix64}")
            arm = _asset(f"BandoriPet-3.2.1-{suffixarm}")
            for machine, matching, other in (("AMD64", x64, arm), ("ARM64", arm, x64)):
                with (
                    self.subTest(channel=channel, machine=machine),
                    patch.object(app_update.sys, "platform", "win32"),
                    patch.object(app_update.platform, "machine", return_value=machine),
                ):
                    self.assertEqual(matching, app_update._select_release_asset([other, matching], channel))
                    self.assertIsNone(app_update._select_release_asset([other], channel))

    def test_updater_stops_every_packaged_gui_process(self):
        self.assertIn("bandori-radial", app_update._PROCESS_NAMES)
        self.assertIn("radial_menu_process", app_update._PROCESS_NAMES)
        self.assertIn("settings_process", app_update._PROCESS_NAMES)
        self.assertIn("chat_process", app_update._PROCESS_NAMES)
        self.assertIn("bandori-pet-native", app_update._PROCESS_NAMES)
        self.assertIn("bandori-wasm-worker", app_update._PROCESS_NAMES)
        for name in ("bandori-lua-worker", "plugin_worker", "bandori-mcp-server", "filesystem-mcp-server"):
            self.assertIn(name, app_update._PROCESS_NAMES)
        self.assertIn("pet_process", app_update._PROCESS_NAMES)

    def test_windows_portable_update_does_not_fall_back_to_msi(self):
        assets = [
            _asset("BandoriPet-3.1.0-mac.zip"),
            _asset("BandoriPet-3.1.0-win64.msi"),
        ]

        with patch.object(app_update.sys, "platform", "win32"):
            selected = app_update._select_release_asset(assets, "portable")

        self.assertIsNone(selected)
        self.assertEqual("", app_update._asset_action(assets[1]["name"], "portable"))

    def test_windows_portable_update_selects_zip_instead_of_msi(self):
        assets = [
            _asset("BandoriPet-3.1.0-WIN-AMD64.msi"),
            _asset("BandoriPet-3.1.0-WIN-AMD64.zip"),
        ]

        with (
            patch.object(app_update.sys, "platform", "win32"),
            patch.object(app_update.platform, "machine", return_value="amd64"),
        ):
            selected = app_update._select_release_asset(assets, "portable")

        self.assertEqual("BandoriPet-3.1.0-WIN-AMD64.zip", selected["name"])

    def test_windows_portable_update_selects_published_7z_asset(self):
        assets = [
            _asset("BandoriPet-3.2.0-win64.7z"),
            _asset("BandoriPet-3.2.0-win64.msi"),
            _asset("BandoriPet-3.2.0-winamd64-setup.exe"),
        ]
        assets[0]["digest"] = "sha256:" + "a" * 64
        release = {"tag_name": "v3.2.0", "assets": assets}
        with (
            patch.object(app_update, "_fetch_latest_release", return_value=release),
            patch.object(app_update, "APP_VERSION", "3.1.0"),
            patch.object(app_update.sys, "platform", "win32"),
            patch.object(app_update.platform, "machine", return_value="amd64"),
        ):
            info = app_update._check_release_update("portable")

        self.assertTrue(info.can_update)
        self.assertEqual("BandoriPet-3.2.0-win64.7z", info.asset_name)
        self.assertEqual("portable_zip", info.action)

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_portable_7z_is_checked_and_staged_before_launch(self):
        import py7zr

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "BandoriPet.exe"
            source.write_bytes(b"new executable")
            archive_path = root / "update.7z"
            with py7zr.SevenZipFile(archive_path, "w") as archive:
                archive.write(source, arcname="BandoriPet/BandoriPet.exe")
            target = root / "installed"
            target.mkdir()
            with (
                patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
                patch.object(app_update, "app_base_dir", return_value=target),
                patch.object(app_update, "_ensure_update_space"),
                patch.object(app_update, "_launch_powershell_script") as launch,
            ):
                app_update._launch_portable_zip_updater(archive_path, hashlib.sha256(archive_path.read_bytes()).hexdigest())
                script = launch.call_args.args[0].read_text(encoding="utf-8")
                stage = next(root.glob("BandoriPetUpdate-*"))
                self.assertEqual(
                    b"new executable", (stage / "BandoriPet" / "BandoriPet.exe").read_bytes()
                )

        self.assertNotIn("Expand-Archive -LiteralPath $zip", script)
        self.assertIn("BandoriPet executable was not found", script)

    def test_macos_update_selects_matching_arm64_dmg(self):
        assets = [
            _asset("BandoriPet-3.1.1-macos-x86_64.dmg"),
            _asset("BandoriPet-3.1.1-mac.zip"),
            _asset("BandoriPet-3.1.1-macos-arm64.dmg"),
        ]

        with (
            patch.object(app_update.sys, "platform", "darwin"),
            patch.object(app_update.platform, "machine", return_value="arm64"),
        ):
            selected = app_update._select_release_asset(assets, "macos_app")

        self.assertEqual(selected["name"], "BandoriPet-3.1.1-macos-arm64.dmg")
        self.assertEqual(
            app_update._asset_action(selected["name"], "macos_app"),
            "install_macos",
        )

    def test_macos_update_uses_newest_release_with_matching_package(self):
        windows_only = {
            "tag_name": "v3.2.0",
            "assets": [_asset("BandoriPet-3.2.0-win64.7z")],
        }
        macos_release = {
            "tag_name": "v3.1.4",
            "html_url": "https://example.invalid/v3.1.4",
            "assets": [
                {**_asset("BandoriPet-3.1.4-macos-arm64.dmg"), "digest": "sha256:" + "a" * 64}
            ],
        }
        with (
            patch.object(app_update, "APP_VERSION", "3.1.3"),
            patch.object(app_update, "_fetch_latest_release", return_value=windows_only),
            patch.object(app_update, "_fetch_recent_releases", return_value=[windows_only, macos_release]),
            patch.object(app_update.sys, "platform", "darwin"),
            patch.object(app_update.platform, "machine", return_value="arm64"),
        ):
            info = app_update._check_release_update("macos_app")

        self.assertTrue(info.can_update)
        self.assertEqual("v3.1.4", info.latest_version)
        self.assertEqual("BandoriPet-3.1.4-macos-arm64.dmg", info.asset_name)
        self.assertEqual("https://example.invalid/v3.1.4", info.release_url)

    def test_macos_current_platform_release_does_not_offer_windows_only_update(self):
        windows_only = {
            "tag_name": "v3.2.0",
            "assets": [_asset("BandoriPet-3.2.0-win64.7z")],
        }
        macos_release = {
            "tag_name": "v3.1.4",
            "assets": [_asset("BandoriPet-3.1.4-macos-arm64.dmg")],
        }
        with (
            patch.object(app_update, "APP_VERSION", "3.1.4"),
            patch.object(app_update, "_fetch_latest_release", return_value=windows_only),
            patch.object(app_update, "_fetch_recent_releases", return_value=[windows_only, macos_release]),
            patch.object(app_update.sys, "platform", "darwin"),
            patch.object(app_update.platform, "machine", return_value="arm64"),
        ):
            info = app_update._check_release_update("macos_app")

        self.assertFalse(info.update_available)
        self.assertFalse(info.can_update)
        self.assertEqual("v3.1.4", info.latest_version)

    def test_macos_update_selects_matching_x86_64_dmg(self):
        assets = [
            _asset("BandoriPet-3.1.1-macos-arm64.dmg"),
            _asset("BandoriPet-3.1.1-macos-x86_64.dmg"),
        ]

        with (
            patch.object(app_update.sys, "platform", "darwin"),
            patch.object(app_update.platform, "machine", return_value="x86_64"),
        ):
            selected = app_update._select_release_asset(assets, "macos_app")

        self.assertEqual(selected["name"], "BandoriPet-3.1.1-macos-x86_64.dmg")

    def test_frozen_macos_uses_macos_app_channel(self):
        with (
            patch.object(app_update.sys, "frozen", True, create=True),
            patch.object(app_update.sys, "platform", "darwin"),
        ):
            self.assertEqual(app_update.detect_update_channel(), "macos_app")

    def test_frozen_linux_uses_linux_portable_channel(self):
        with (
            patch.object(app_update.sys, "frozen", True, create=True),
            patch.object(app_update.sys, "platform", "linux"),
        ):
            self.assertEqual(app_update.detect_update_channel(), "linux_portable")

    def test_linux_update_selects_matching_zip(self):
        assets = [
            _asset("BandoriPet-3.1.4-WIN-AMD64.zip"),
            _asset("BandoriPet-3.1.4-LINUX-AMD64.zip"),
        ]
        with (
            patch.object(app_update.sys, "platform", "linux"),
            patch.object(app_update.platform, "machine", return_value="x86_64"),
        ):
            selected = app_update._select_release_asset(assets, "linux_portable")

        self.assertEqual("BandoriPet-3.1.4-LINUX-AMD64.zip", selected["name"])
        self.assertEqual("install_linux", app_update._asset_action(selected["name"], "linux_portable"))

    def test_apply_linux_update_downloads_and_launches_linux_updater(self):
        info = app_update.UpdateInfo(
            channel="linux_portable",
            action="install_linux",
            download_url="https://example.invalid/linux.zip",
            asset_name="BandoriPet-LINUX-AMD64.zip",
            asset_size=10,
            asset_sha256="a" * 64,
        )
        archive = Path("/tmp/linux.zip")
        with (
            patch.object(app_update, "_download_asset", return_value=archive) as download,
            patch.object(app_update, "_launch_linux_zip_updater") as launch,
        ):
            result = app_update.apply_update(info)

        download.assert_called_once()
        launch.assert_called_once_with(archive, info.asset_sha256)
        self.assertTrue(result.success)
        self.assertTrue(result.exits_app)

    def test_macos_updater_stages_app_and_preserves_user_data(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update.sys, "platform", "darwin"),
            patch.object(
                app_update.sys,
                "executable",
                "/Applications/BandoriPet.app/Contents/MacOS/BandoriPet",
            ),
            patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
            patch.object(app_update.subprocess, "Popen") as popen,
        ):
            app_update._launch_macos_updater(Path(temp_dir) / "update.dmg", "a" * 64)
            helpers = list(Path(temp_dir, "BandoriPetUpdate").glob("apply-macos-helper-*.sh"))
            helper = helpers[0].read_text(encoding="utf-8")

        self.assertIn("stage_user_data", helper)
        self.assertIn("/models", helper)
        self.assertIn("../Resources/models", helper)
        self.assertIn("/revue_starlight_models", helper)
        self.assertIn("/chat_attachments", helper)
        self.assertIn("/plugin_data", helper)
        self.assertIn("/plugins", helper)
        self.assertIn("/.runtime", helper)
        self.assertIn(".update-stage-", helper)
        self.assertIn("codesign --verify --deep --strict", helper)
        self.assertIn("target_existed=0", helper)
        self.assertIn('"$target_existed" -ne 1', helper)
        self.assertIn("required_kb=", helper)
        self.assertLess(helper.index("required_kb="), helper.index("/usr/bin/pgrep"))
        self.assertLess(helper.index('stage_user_data "$target" ""'), helper.index("available_kb="))
        replacement = helper.index('/bin/mv "$target" "$backup"')
        self.assertLess(helper.index('stage_user_data "$target" "$stage"'), replacement)
        self.assertLess(helper.index('codesign --verify --deep --strict "$stage"'), replacement)
        self.assertIn('/bin/mv "$backup" "$target" || exit 1', helper)
        self.assertNotIn('/bin/rm -rf "$target"', helper)
        self.assertIn("Print :CFBundleExecutable", helper)
        self.assertIn("Print :CFBundleIdentifier", helper)
        self.assertLess(helper.index("/usr/bin/shasum -a 256"), helper.index("/usr/bin/hdiutil attach"))
        self.assertIn('"$target"/Contents/MacOS/*)', helper)
        self.assertIn('/bin/ps -p "$pid" -o comm=', helper)
        popen.assert_called_once()

    def test_update_space_check_rejects_insufficient_capacity(self):
        usage = shutil._ntuple_diskusage(total=1024, used=900, free=124)
        with patch.object(app_update.shutil, "disk_usage", return_value=usage):
            with self.assertRaisesRegex(RuntimeError, "Insufficient disk space"):
                app_update._ensure_update_space(Path("."), 200, "testing")

    def test_portable_space_check_includes_obsolete_managed_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "app"
            target.mkdir()
            (target / "obsolete.bin").write_bytes(b"x" * 100)
            (target / app_update._MANAGED_FILES_MANIFEST).write_text(
                "obsolete.bin\n../outside.bin\nconfig.json\n",
                encoding="utf-8",
            )
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("new.bin", b"new")
                archive.writestr(app_update._MANAGED_FILES_MANIFEST, "new.bin\n")
            with patch.object(app_update, "_ensure_update_space") as ensure:
                app_update._check_portable_update_space(package, target)

        required = ensure.call_args_list[0].args[1]
        self.assertGreaterEqual(required, app_update._UPDATE_DISK_MARGIN_BYTES + 100)

    def test_macos_zip_checks_unpacked_temp_space(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            package = Path(temp_dir) / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("BandoriPet.app/Contents/MacOS/BandoriPet", b"x" * 1024)
            with patch.object(app_update, "_ensure_update_space") as ensure:
                app_update._check_macos_package_space(package)

        self.assertGreaterEqual(ensure.call_args.args[1], 1024 + app_update._UPDATE_DISK_MARGIN_BYTES)

    def test_open_url_falls_back_to_direct_connection_when_proxy_fails(self):
        request = app_update.urllib.request.Request("https://example.invalid/update")
        response = io.BytesIO(b"update")

        with (
            patch.object(
                app_update.urllib.request,
                "getproxies",
                return_value={"https": "http://127.0.0.1:7897"},
            ),
            patch.object(
                app_update.urllib.request,
                "urlopen",
                side_effect=urllib.error.URLError(TimeoutError("proxy timed out")),
            ),
            patch.object(
                app_update,
                "_direct_url_opener",
                return_value=lambda *_args, **_kwargs: response,
            ),
        ):
            opened = app_update._open_url(request, timeout=1, purpose="testing")

        self.assertEqual(opened.read(), b"update")

    def test_git_check_blocks_diverged_branch(self):
        outputs = {
            ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): "origin/main",
            ("fetch", "--tags", "--prune", "origin"): "",
            ("rev-list", "--left-right", "--count", "HEAD...origin/main"): "2\t3",
            ("rev-parse", "--short", "HEAD"): "aaaaaaa",
            ("rev-parse", "--short", "origin/main"): "bbbbbbb",
            ("status", "--porcelain", "--untracked-files=no"): "",
        }

        def run_git(args, _cwd, timeout=60):
            return outputs[tuple(args)]

        with patch.object(app_update, "_run_git", side_effect=run_git):
            info = app_update._check_git_update(Path("/repo"))

        self.assertTrue(info.update_available)
        self.assertFalse(info.can_update)
        self.assertEqual(info.commits_ahead, 2)
        self.assertEqual(info.commits_behind, 3)
        self.assertIn("diverged", info.detail)

    def test_git_apply_skips_pip_when_requirements_did_not_change(self):
        run_git = MagicMock(
            side_effect=[
                "origin/main",
                "old",
                "",
                "",
                "new",
                "",
            ]
        )
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update, "_run_git", run_git),
            patch.object(app_update.subprocess, "run") as run_process,
        ):
            Path(temp_dir, "requirements.txt").write_text("example\n", encoding="utf-8")
            app_update._apply_git_update(Path(temp_dir))

        run_process.assert_not_called()
        self.assertIn(
            call(
                ["diff", "--name-only", "old", "new", "--", "requirements.txt"],
                Path(temp_dir),
                timeout=30,
            ),
            run_git.call_args_list,
        )

    def test_git_apply_rolls_back_when_dependency_install_fails(self):
        def run_git(args, _cwd, timeout=60):
            outputs = {
                ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): "origin/main",
                ("rev-parse", "HEAD"): "old-commit",
                ("status", "--porcelain", "--untracked-files=no"): "",
                ("pull", "--ff-only", "origin", "main"): "",
                ("diff", "--name-only", "old-commit", "new-commit", "--", "requirements.txt"): "requirements.txt",
                ("reset", "--keep", "old-commit"): "",
            }
            if tuple(args) == ("rev-parse", "HEAD") and run_git.after_pull:
                return "new-commit"
            if tuple(args) == ("pull", "--ff-only", "origin", "main"):
                run_git.after_pull = True
            return outputs[tuple(args)]

        run_git.after_pull = False
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update, "_run_git", side_effect=run_git) as git,
            patch.object(
                app_update.subprocess,
                "run",
                side_effect=subprocess.CalledProcessError(1, ["pip"]),
            ),
        ):
            Path(temp_dir, "requirements.txt").write_text("example\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "restored"):
                app_update._apply_git_update(Path(temp_dir))

        self.assertIn(call(["reset", "--keep", "old-commit"], Path(temp_dir), timeout=60), git.call_args_list)

    def test_git_apply_refuses_new_tracked_changes_before_pull(self):
        run_git = MagicMock(side_effect=["origin/main", "old", " M app.py"])

        with (
            patch.object(app_update, "_run_git", run_git),
            self.assertRaisesRegex(RuntimeError, "Tracked files changed"),
        ):
            app_update._apply_git_update(Path("/repo"))

        self.assertNotIn(
            call(["pull", "--ff-only", "origin", "main"], Path("/repo"), timeout=180),
            run_git.call_args_list,
        )

    def test_incomplete_download_removes_partial_file(self):
        response = io.BytesIO(b"short")
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            with (
                patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
                patch.object(app_update, "_open_url", return_value=response),
                self.assertRaisesRegex(RuntimeError, "incomplete"),
            ):
                app_update._download_asset(
                    "https://example.invalid/update.msi",
                    "BandoriPet-update.msi",
                    expected_size=10,
                    expected_sha256=hashlib.sha256(b"short").hexdigest(),
                )

            download_dir = temp_path / "BandoriPetUpdate"
            self.assertFalse((download_dir / "BandoriPet-update.msi").exists())
            self.assertFalse((download_dir / "BandoriPet-update.msi.part").exists())

    def test_portable_updater_script_backs_up_and_restores_replaced_entries(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
            patch.object(app_update, "_check_portable_update_space"),
            patch.object(app_update, "_launch_powershell_script") as launch,
        ):
            app_update._launch_portable_zip_updater(Path(temp_dir) / "update.zip", "a" * 64)
            script_path = launch.call_args.args[0]
            script = script_path.read_text(encoding="utf-8")
        self.assertIn("$backup", script)
        self.assertIn("$replacementStarted = $false", script)
        self.assertIn("$processesStopped = $false", script)
        self.assertIn("Copy-Item -LiteralPath $existing -Destination $backup", script)
        self.assertIn("if ($replacementStarted)", script)
        self.assertIn("BandoriPet update failed", script)
        self.assertIn("$rollbackFailed = $false", script)
        self.assertIn("Backup retained at: $backup", script)
        self.assertIn("if ($processesStopped -and (-not $rollbackFailed)", script)
        self.assertIn("Start-Process -FilePath $app", script)
        self.assertIn("$oldManifest", script)
        self.assertIn("$obsoleteNames", script)
        self.assertIn("$targetPrefix", script)
        self.assertIn("$_.Path.StartsWith($targetPrefix", script)

    def test_linux_updater_script_backs_up_rolls_back_and_preserves_user_data(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(app_update.sys, "platform", "linux"),
            patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
            patch.object(app_update, "app_base_dir", return_value=Path(temp_dir) / "app"),
            patch.object(app_update, "_check_portable_update_space"),
            patch.object(app_update.subprocess, "Popen") as popen,
        ):
            app_dir = Path(temp_dir) / "app"
            app_dir.mkdir()
            app_update._launch_linux_zip_updater(Path(temp_dir) / "update.zip", "a" * 64)
            scripts = list(Path(temp_dir, "BandoriPetUpdate").glob("apply-linux-*.sh"))
            script = scripts[0].read_text(encoding="utf-8")

        self.assertIn("command -v unzip", script)
        self.assertLess(script.index("sha256sum <"), script.index("command -v unzip"))
        self.assertIn("command -v bsdtar", script)
        # All three loops (backup, obsolete members and install) must spare private entries.
        exclusions = [line.strip().split(")")[0].split("|") for line in script.splitlines() if ") continue ;;" in line]
        self.assertEqual(len(exclusions), 3)
        for pattern in exclusions:
            self.assertEqual(set(pattern), set(app_update._PORTABLE_UPDATE_PROTECTED_FILES))
            self.assertTrue({"models", "chat_attachments", "plugins", "plugin_data", "data.db-journal"} <= set(pattern))
        self.assertIn("replacement_started=0", script)
        self.assertIn("rollback_failed=0", script)
        self.assertIn('cp -a -- "$existing" "$backup/"', script)
        self.assertIn('if [[ "$processes_stopped" -eq 1 && "$rollback_failed" -eq 0', script)
        self.assertIn('old_manifest="$target/.bandoripet-managed-files"', script)
        self.assertIn('obsolete_names+=("$name")', script)
        self.assertIn('readlink -f "/proc/$pid/exe"', script)
        self.assertRegex(script, r"for process_name in .*\bbandori-radial\b")
        self.assertRegex(script, r"for executable in .*\bbandori-radial\b")
        self.assertRegex(script, r"for process_name in .*\bbandori-wasm-worker\b")
        self.assertRegex(script, r"for executable in .*\bbandori-wasm-worker\b")
        for name in ("bandori-lua-worker", "plugin_worker", "bandori-mcp-server", "filesystem-mcp-server"):
            self.assertRegex(script, rf"for process_name in .*\b{name}\b")
            self.assertRegex(script, rf"for executable in .*\b{name}\b")
        self.assertNotRegex(script, r"for executable in .*\bpet_process\b")
        self.assertIn('pgrep -x "${process_name:0:15}"', script)
        self.assertIn('[[ "${executable##*/}" == "$process_name" ]]', script)
        self.assertIn('"$target"/*) kill "$pid"', script)
        popen.assert_called_once()

    def test_download_rejects_sha256_mismatch_and_removes_partial_file(self):
        response = io.BytesIO(b"update")
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(app_update.tempfile, "gettempdir", return_value=temp_dir),
                patch.object(app_update, "_open_url", return_value=response),
                self.assertRaisesRegex(RuntimeError, "SHA-256 verification"),
            ):
                app_update._download_asset(
                    "https://example.invalid/update.msi",
                    "BandoriPet-update.msi",
                    expected_size=6,
                    expected_sha256="0" * 64,
                )

            download_dir = Path(temp_dir) / "BandoriPetUpdate"
            self.assertFalse((download_dir / "BandoriPet-update.msi").exists())
            self.assertFalse((download_dir / "BandoriPet-update.msi.part").exists())

    def test_release_digest_enables_verified_update(self):
        asset = _asset("BandoriPet-3.1.0-win64.zip")
        asset["digest"] = "sha256:" + "a" * 64
        release = {
            "tag_name": "99.0.0",
            "name": "99.0.0",
            "assets": [asset],
        }
        with (
            patch.object(app_update, "_fetch_latest_release", return_value=release),
            patch.object(app_update.sys, "platform", "win32"),
            patch.object(app_update.platform, "machine", return_value="amd64"),
        ):
            info = app_update._check_release_update("portable")

        self.assertTrue(info.can_update)
        self.assertEqual("a" * 64, info.asset_sha256)

    def test_checksum_manifest_matches_selected_asset(self):
        content = (
            f"{'b' * 64}  BandoriPet-3.1.0-win64.zip\n"
            f"{'c' * 64}  BandoriPet-3.1.0-macos.zip\n"
        )
        self.assertEqual(
            "b" * 64,
            app_update._parse_checksum_file(
                content,
                "BandoriPet-3.1.0-win64.zip",
            ),
        )

    def test_registry_display_icon_path_matches_install_directory(self):
        base = str(Path("C:/Program Files/BandoriPet").resolve()).lower()
        value = '"C:/Program Files/BandoriPet/BandoriPet.exe",0'
        self.assertTrue(app_update._path_matches_base(value, base))


if __name__ == "__main__":
    unittest.main()
