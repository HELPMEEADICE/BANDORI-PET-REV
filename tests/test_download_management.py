import tempfile
import time
import unittest
import json
from pathlib import Path
from unittest.mock import Mock, patch

from settings_window.pages.download_manager import (
    DownloadManagementPageMixin,
    discover_download_model_sources,
    scan_download_model_sources,
)
from settings_window.settings_window import SettingsWindow
from settings_window.workers import ModelPackageDownloadWorker


class _DownloadResponse:
    headers = {"Content-Length": "7"}

    def __init__(self):
        self._chunks = [bytes.fromhex("28 b5 2f fd") + b"new", b""]

    def read(self, _size):
        return self._chunks.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _TruncatedDownloadResponse(_DownloadResponse):
    headers = {"Content-Length": "10"}


class _FailingDownloadResponse:
    headers = {"Content-Length": "10"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _size):
        raise OSError("connection lost")


def _write_valid_folder_model(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "model.moc").write_bytes(b"moc")
    (root / "texture.png").write_bytes(b"png")
    (root / "model.json").write_text(
        json.dumps({"model": "model.moc", "textures": ["texture.png"]}),
        encoding="utf-8",
    )


class _Signal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)


class _DownloadWorker:
    def __init__(self, *_args, **_kwargs):
        self.progress = _Signal()
        self.finished = _Signal()
        self.error = _Signal()
        self.started = False

    def start(self):
        self.started = True


class _Widget:
    def __init__(self):
        self.enabled = True
        self.visible = False
        self.text = ""
        self.range = None
        self.value = None

    def setEnabled(self, enabled):
        self.enabled = enabled

    def setRange(self, minimum, maximum):
        self.range = (minimum, maximum)

    def setValue(self, value):
        self.value = value

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def setText(self, text):
        self.text = text


class _DownloadPage(DownloadManagementPageMixin):
    pass


class DownloadManagementTests(unittest.TestCase):
    def test_cancelled_pool_is_joined_before_the_thread_stops(self):
        from threading import Event

        worker = ModelPackageDownloadWorker(["slow", "quick"], Path("."))
        entered, release = Event(), Event()

        def download(key):
            if key == "slow":
                entered.set()
                release.wait(5)
            else:
                entered.wait(3)
                worker._cancel_event.set()
            return "cancelled"

        worker._download_one = download
        worker.start()
        try:
            self.assertTrue(worker._cancel_event.wait(3))
            self.assertFalse(worker.wait(100))
        finally:
            release.set()
            self.assertTrue(worker.wait(3000))

    def test_cancelled_download_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            part = models_dir / "kasumi.zst.part"
            part.write_bytes(b"partial")
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._cancel_event.set()

            result = worker._download_one("kasumi")

            self.assertEqual("cancelled", result)
            self.assertFalse(part.exists())

    def test_cancelled_download_ignores_partial_cleanup_failure(self):
        worker = ModelPackageDownloadWorker(["kasumi"], Path("."), overwrite=True)
        worker._cancel_event.set()

        with patch.object(Path, "unlink", side_effect=OSError("file is busy")):
            result = worker._download_one("kasumi")

        self.assertEqual("cancelled", result)

    def test_cancelled_overwrite_keeps_existing_model(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            target = models_dir / "kasumi.zst"
            target.write_bytes(b"working-model")
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._cancel_event.set()

            worker._download_one("kasumi")

            self.assertEqual(b"working-model", target.read_bytes())

    def test_request_interruption_closes_active_responses(self):
        worker = ModelPackageDownloadWorker(["kasumi"], Path("."), overwrite=True)
        response = Mock()
        worker._active_responses.add(response)

        worker.requestInterruption()

        self.assertTrue(worker._cancel_event.is_set())
        response.close.assert_called_once()

    def test_discovers_zst_and_folder_sources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "kasumi.zst").write_bytes(b"archive")
            _write_valid_folder_model(root / "custom" / "default")

            sources = discover_download_model_sources([root])

        self.assertEqual(["kasumi.zst"], [path.name for path in sources["kasumi"]["archives"]])
        self.assertEqual(["custom"], [path.name for path in sources["custom"]["folders"]])

    def test_scans_source_sizes_before_rendering(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "kasumi.zst").write_bytes(b"archive")
            _write_valid_folder_model(root / "custom" / "default")

            sources = scan_download_model_sources([root])

        self.assertEqual(7, sources["kasumi"]["archive_size"])
        self.assertGreater(sources["custom"]["folder_size"], 2)

    def test_cached_download_page_does_not_start_another_scan(self):
        page = _DownloadPage()
        page._download_manager_list_layout = object()
        page._download_manager_workers = {}
        page._download_manager_loaded = True
        page._download_manager_scan_worker = None

        with patch(
            "settings_window.pages.download_manager.DownloadManagerScanWorker"
        ) as scan_worker:
            page._refresh_download_management_page()

        scan_worker.assert_not_called()

    def test_overwrite_download_replaces_existing_zst_package(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            target = models_dir / "kasumi.zst"
            target.write_bytes(b"old")
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._started_at = time.monotonic()

            with patch("settings_window.workers.urllib.request.urlopen", return_value=_DownloadResponse()):
                worker._download_one("kasumi")

            self.assertEqual(bytes.fromhex("28 b5 2f fd") + b"new", target.read_bytes())

    def test_truncated_download_keeps_existing_zst_package(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            target = models_dir / "kasumi.zst"
            target.write_bytes(b"working-model")
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._started_at = time.monotonic()

            with patch(
                "settings_window.workers.urllib.request.urlopen",
                return_value=_TruncatedDownloadResponse(),
            ):
                with self.assertRaisesRegex(RuntimeError, "incomplete response"):
                    worker._download_one("kasumi")

            self.assertEqual(b"working-model", target.read_bytes())
            self.assertFalse((models_dir / "kasumi.zst.part").exists())

    def test_failed_download_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._started_at = time.monotonic()

            with patch(
                "settings_window.workers.urllib.request.urlopen",
                return_value=_FailingDownloadResponse(),
            ):
                with self.assertRaisesRegex(OSError, "connection lost"):
                    worker._download_one("kasumi")

            self.assertFalse((models_dir / "kasumi.zst.part").exists())

    def test_partial_cleanup_failure_preserves_original_download_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            worker = ModelPackageDownloadWorker(
                ["kasumi"], Path(temp_dir), overwrite=True
            )
            worker._started_at = time.monotonic()

            with patch(
                "settings_window.workers.urllib.request.urlopen",
                return_value=_FailingDownloadResponse(),
            ), patch.object(Path, "unlink", side_effect=OSError("file is busy")):
                with self.assertRaisesRegex(OSError, "connection lost"):
                    worker._download_one("kasumi")

    def test_skipped_download_removes_stale_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            target = models_dir / "kasumi.zst"
            target.write_bytes(b"working-model")
            part = models_dir / "kasumi.zst.part"
            part.write_bytes(b"stale")

            result = ModelPackageDownloadWorker(["kasumi"], models_dir)._download_one("kasumi")

            self.assertEqual("skipped", result)
            self.assertFalse(part.exists())

    def test_failed_atomic_replace_keeps_existing_zst_package(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = Path(temp_dir)
            target = models_dir / "kasumi.zst"
            target.write_bytes(b"working-model")
            worker = ModelPackageDownloadWorker(["kasumi"], models_dir, overwrite=True)
            worker._started_at = time.monotonic()

            with patch(
                "settings_window.workers.urllib.request.urlopen",
                return_value=_DownloadResponse(),
            ), patch.object(Path, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    worker._download_one("kasumi")

            self.assertEqual(b"working-model", target.read_bytes())

    def test_wizard_footer_update_is_safe_outside_first_run_wizard(self):
        SettingsWindow._update_wizard_footer(object())

    def test_download_manager_starts_independent_workers_per_model(self):
        page = _DownloadPage()
        kasumi_button = _Widget()
        arisa_button = _Widget()
        page._download_manager_workers = {}
        page._download_manager_refresh_btn = _Widget()
        page._download_manager_action_buttons = {
            "kasumi": kasumi_button,
            "arisa": arisa_button,
        }
        page._download_manager_rows = {
            character: {
                "button": button,
                "progress": _Widget(),
                "progress_label": _Widget(),
            }
            for character, button in page._download_manager_action_buttons.items()
        }

        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "settings_window.pages.download_manager.MODELS_DIR", Path(temp_dir)
        ), patch(
            "settings_window.pages.download_manager.ModelPackageDownloadWorker",
            _DownloadWorker,
        ):
            page._start_download_manager_package("kasumi", force=True)
            page._start_download_manager_package("arisa", force=True)

        self.assertEqual({"kasumi", "arisa"}, set(page._download_manager_workers))
        self.assertFalse(kasumi_button.enabled)
        self.assertFalse(arisa_button.enabled)
        self.assertTrue(page._download_manager_rows["kasumi"]["progress"].visible)
        self.assertTrue(page._download_manager_rows["arisa"]["progress"].visible)
        self.assertFalse(page._download_manager_refresh_btn.enabled)


if __name__ == "__main__":
    unittest.main()
