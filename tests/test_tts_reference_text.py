import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

from bandori_core.config_manager import ConfigManager
from settings_window.pages.tts import TTSPageMixin


class _SettingsHarness(QWidget, TTSPageMixin):
    def __init__(self, config):
        super().__init__()
        self._cfg = config
        self._model_manager = SimpleNamespace(characters={})

    def _make_theme_widget(self, widget):
        return widget

    def _connect_theme_changed(self, callback):
        pass

    def _config_save_deferred(self):
        return False


class TTSReferenceTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_settings_default_position_save_and_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"tts_enabled": true}', encoding="utf-8")
            config = ConfigManager(path)
            window = _SettingsHarness(config)
            page = window._build_tts_page()
            self.assertFalse(window._tts_use_reference_text.isChecked())
            self.assertIs(config.get("tts_use_reference_text"), False)
            body = window._tts_translate_to_selected_language.parentWidget()
            self.assertIs(window._tts_use_reference_text.parentWidget(), body)
            rows = [body.layout().itemAt(i).layout() for i in range(body.layout().count())
                    if body.layout().itemAt(i).layout() is not None]
            translate_row = next(i for i, row in enumerate(rows) if
                                 row.indexOf(window._tts_translate_to_selected_language) >= 0)
            self.assertGreaterEqual(rows[translate_row + 1].indexOf(window._tts_use_reference_text), 0)
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    window._tts_use_reference_text.setChecked(enabled)
                    self.assertEqual(enabled, window._current_tts_config(include_llm=True)["tts_use_reference_text"])
                    self.assertTrue(window._save_tts_config(show_info=False))
                    reloaded = ConfigManager(path)
                    self.assertEqual(enabled, reloaded.get("tts_use_reference_text"))
                    window._cfg = reloaded
                    window._tts_use_reference_text.setChecked(not enabled)
                    window._load_tts_config()
                    self.assertEqual(enabled, window._tts_use_reference_text.isChecked())
            page.deleteLater()
            window.deleteLater()

    def test_preset_switch_lock_and_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"tts_language":"English","tts_translate_to_selected_language":false}')
            window = _SettingsHarness(ConfigManager(path))
            page = window._build_tts_page()
            original = window._current_tts_config()
            original_label = window._tts_stream_label.text()
            self.assertEqual("qwen3", window._tts_preset.currentRouteKey())
            window._tts_preset.widget("irodori").click()
            self.assertEqual("irodori", window._tts_preset.currentRouteKey())
            self.assertFalse(window._tts_language.isEnabled())
            self.assertFalse(window._tts_translate_to_selected_language.isEnabled())
            self.assertNotEqual(original_label, window._tts_stream_label.text())
            self.assertTrue(window._tts_streaming.isEnabled())
            self.assertFalse(window._tts_streaming.isChecked())
            window._tts_streaming.setChecked(True)
            self.assertTrue(window._save_tts_config(show_info=False))
            window._cfg = ConfigManager(path)
            snapshot = {key: window._cfg.get(key) for key in window._current_tts_config()}
            self.assertEqual("irodori", snapshot["tts_preset"])
            self.assertEqual("Japanese", snapshot["tts_language"])
            self.assertTrue(snapshot["tts_translate_to_selected_language"])
            window._tts_preset.widget("qwen3").click()
            window._load_tts_config()
            self.assertEqual("irodori", window._tts_preset.currentRouteKey())
            self.assertTrue(window._tts_streaming.isChecked())
            window._tts_preset.widget("qwen3").click()
            self.assertTrue(window._tts_language.isEnabled())
            self.assertTrue(window._tts_translate_to_selected_language.isEnabled())
            self.assertEqual(original_label, window._tts_stream_label.text())
            self.assertEqual(original, window._current_tts_config())
            page.deleteLater()
            window.deleteLater()


if __name__ == "__main__":
    unittest.main()
