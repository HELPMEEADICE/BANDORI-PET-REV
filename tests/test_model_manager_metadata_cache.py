import unittest
from unittest import mock

from bandori_models.model_manager import ModelManager


class ModelManagerMetadataCacheTest(unittest.TestCase):
    def test_detail_reads_one_snapshot_per_costume_without_retaining_stale_actions(self):
        from settings_window.workers import ModelDetailMetadataWorker

        manager = ModelManager(discover_models=False)
        manager._model_paths[("kasumi", "live_default")] = "kasumi/model.json"
        item = {"character": "kasumi", "costume": "live_default", "click_motion_profile_name": "auto"}
        snapshots = [
            {"motions": ["tap"], "expressions": ["smile"]},
            {"motions": ["wave"], "expressions": []},
        ]
        results = []
        with mock.patch("bandori_models.model_manager._asset_request", side_effect=snapshots) as request:
            for _ in snapshots:
                worker = ModelDetailMetadataWorker(manager, item)
                worker.metadata_loaded.connect(results.append)
                worker.run()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(
            [{"motions": data["motions"], "expressions": data["expressions"]} for data in results],
            snapshots,
        )

    def test_native_summary_bypasses_python_json_reader(self):
        manager = ModelManager(scan_models=False)
        manager._model_paths[("kasumi", "live_default")] = "kasumi/model.json"
        summary = {"format": "moc3", "motions": ["tap"], "expressions": ["smile"]}
        with mock.patch("bandori_models.model_manager._asset_request", return_value=summary) as request:
            self.assertEqual("moc3", manager.get_model_format("kasumi", "live_default"))
            self.assertEqual(["tap"], manager.get_motion_names("kasumi", "live_default"))
            self.assertEqual(["smile"], manager.get_expression_names("kasumi", "live_default"))
            request.assert_called_with("model_metadata", path="kasumi/model.json")

    def test_native_metadata_tracks_manifest_replacements(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        manager = ModelManager(discover_models=False)
        with TemporaryDirectory() as root:
            path = Path(root) / "model.json"
            manager._model_paths[("kasumi", "live_default")] = str(path)
            path.write_text('{"motions":{"tap":[],"idle":[]},"expressions":[{"name":"smile"}]}', encoding="utf-8")
            self.assertEqual(["idle", "tap"], manager.get_motion_names("kasumi", "live_default"))
            self.assertEqual(["smile"], manager.get_expression_names("kasumi", "live_default"))
            path.write_text('{"motions":{"wave":[]}}', encoding="utf-8")
            self.assertEqual(["wave"], manager.get_motion_names("kasumi", "live_default"))
            self.assertEqual([], manager.get_expression_names("kasumi", "live_default"))

    def test_scans_do_not_preflight_model_directories(self):
        manager = ModelManager.__new__(ModelManager)
        manager._model_paths = {}
        manager._character_images = {}
        manager._characters = {}

        with mock.patch("bandori_models.model_manager.has_valid_model_directory", side_effect=AssertionError("preflight")), \
             mock.patch("bandori_models.model_manager.model_search_dirs", return_value=[]):
            manager._scan_model_keys()
            manager._scan()

    def test_missing_character_image_uses_scan_cache_without_disk_fallback(self):
        manager = ModelManager.__new__(ModelManager)
        manager._character_images = {}

        with mock.patch.object(
            manager,
            "_find_dir_character_image",
            side_effect=AssertionError("unexpected disk lookup"),
        ):
            self.assertEqual("", manager.get_character_image_path("missing"))


if __name__ == "__main__":
    unittest.main()
