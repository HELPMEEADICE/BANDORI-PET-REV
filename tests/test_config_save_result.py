import json
import multiprocessing
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch

from bandori_core.config_manager import DEFAULTS, ConfigManager, _config_file_lock


def _save_from_process(path, key, value, ready, start):
    config = ConfigManager(path)
    config.set(key, value)
    ready.set()
    if not start.wait(30) or not config.save():
        raise RuntimeError("Child could not save config")


@contextmanager
def _block_config_replace(path):
    if os.name == "nt":
        # CRT handles allow other readers but do not share deletion on Windows.
        with path.open("rb"):
            yield
    else:
        mode = path.parent.stat().st_mode
        path.parent.chmod(0o500)
        try:
            yield
        finally:
            path.parent.chmod(mode)


class ConfigSaveResultTests(unittest.TestCase):
    @patch("bandori_core.config_manager._native_config", None)
    def test_python_save_merges_runtime_updates_and_explicit_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            ui = ConfigManager(path)
            runtime = ConfigManager(path)
            original_fps = ui.get("fps")
            runtime.set("proactive_care_policy", {"last_skip_reason": "busy"})
            runtime.set("fps", original_fps + 1)
            runtime.set("llm_model_id", "other-model")
            self.assertTrue(runtime.save(care_runtime=True))

            ui.set("proactive_care_policy", {"global_cooldown_minutes": 15})
            self.assertTrue(ui.save(patch={"fps": original_fps}))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["fps"], original_fps)
            self.assertEqual(saved["llm_model_id"], "other-model")
            self.assertEqual(saved["proactive_care_policy"], {
                "global_cooldown_minutes": 15, "last_skip_reason": "busy",
            })

    @patch("bandori_core.config_manager._native_config", None)
    def test_python_replace_failure_preserves_file_and_pending_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_bytes(b"{}")
            config = ConfigManager(path)
            config.set("llm_model_id", "test-model")
            with patch("os.replace", side_effect=OSError("replace failed")):
                self.assertFalse(config.save())
            self.assertEqual(path.read_bytes(), b"{}")
            self.assertFalse(list(path.parent.glob("config.json.*.tmp")))
            self.assertTrue(config.save())
            self.assertEqual(ConfigManager(path).get("llm_model_id"), "test-model")

    def test_save_returns_true_after_file_is_written(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            config = ConfigManager(path)
            config.set("language", "ja")

            self.assertIs(config.save(), True)

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual("ja", saved["language"])

    def test_model_picker_state_survives_save_and_reload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            config = ConfigManager(path)
            picker_state = {
                "recent_characters": ["kasumi"],
                "favorite_characters": [],
                "recent_costumes": ["kasumi:live_default"],
                "favorite_costumes": ["kasumi:school_winter"],
            }
            config.set("model_picker_state", picker_state)

            self.assertTrue(config.save())
            reloaded = ConfigManager(path)

            self.assertEqual(picker_state, reloaded.get("model_picker_state"))

    def test_save_preserves_document_format_and_python_numeric_semantics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text('{"fps":30,"tts_temperature":1e309}', encoding="utf-8")
            config = ConfigManager(path)
            config.set("fps", 30.0)
            config.set("asr_language", "中文")
            path.write_text('{"fps":60,"tts_temperature":1e309}', encoding="utf-8")

            self.assertIs(config.save(), True)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(list(DEFAULTS), list(saved))
            self.assertEqual(60, saved["fps"])
            self.assertEqual(float("inf"), saved["tts_temperature"])
            expected = json.dumps(saved, indent=2, ensure_ascii=False).replace("\n", os.linesep)
            self.assertEqual(expected.encode("utf-8"), path.read_bytes())

    def test_save_returns_false_when_existing_config_cannot_be_merged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({"language": "zh_CN"}), encoding="utf-8")
            config = ConfigManager(path)
            config.set("dark_theme", True)
            path.write_text("[]", encoding="utf-8")

            self.assertIs(config.save(), False)
            self.assertEqual(b"[]", path.read_bytes())

    @unittest.skipIf(os.name != "nt" and os.geteuid() == 0, "root can write to read-only directories")
    def test_failed_write_preserves_disk_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            original = b'{"language":"zh_CN"}'
            path.write_bytes(original)
            config = ConfigManager(path)
            config.set("language", "ja")

            with _block_config_replace(path):
                self.assertIs(config.save(), False)

            self.assertEqual(original, path.read_bytes())
            self.assertEqual([], list(path.parent.glob("config.json.*.tmp")))
            self.assertEqual("ja", config.get("language"))
            self.assertIs(config.save(), True)
            self.assertEqual("ja", json.loads(path.read_text(encoding="utf-8"))["language"])

    def test_two_managers_preserve_disjoint_updates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            first = ConfigManager(path)
            second = ConfigManager(path)

            first.set("language", "ja")
            self.assertTrue(first.save())
            second.set("dark_theme", True)
            self.assertTrue(second.save())

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual("ja", saved["language"])
            self.assertTrue(saved["dark_theme"])

    def test_concurrent_processes_preserve_disjoint_updates(self):
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            start = context.Event()
            workers = []
            try:
                for key, value in (("language", "ja"), ("dark_theme", True)):
                    ready = context.Event()
                    worker = context.Process(target=_save_from_process, args=(path, key, value, ready, start))
                    worker.start()
                    workers.append((worker, ready))
                for _, ready in workers:
                    self.assertTrue(ready.wait(30))
                start.set()
                for worker, _ in workers:
                    worker.join(30)
                    self.assertEqual(0, worker.exitcode)
            finally:
                start.set()
                for worker, _ in workers:
                    if worker.is_alive():
                        worker.terminate()
                    worker.join(5)
                    worker.close()

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual("ja", saved["language"])
            self.assertTrue(saved["dark_theme"])

    def test_native_writer_waits_for_python_reader_lock(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            config = ConfigManager(path)
            entered = Event()

            def save():
                entered.set()
                return config.save()

            with ThreadPoolExecutor(max_workers=1) as executor:
                with _config_file_lock(path):
                    result = executor.submit(save)
                    self.assertTrue(entered.wait(5))
                    with self.assertRaises(FutureTimeout):
                        result.result(timeout=0.2)
                    self.assertFalse(path.exists())
                self.assertIs(result.result(timeout=5), True)


if __name__ == "__main__":
    unittest.main()
