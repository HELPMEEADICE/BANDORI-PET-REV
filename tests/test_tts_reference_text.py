import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

from bandori_chat.chat_config_snapshots import tts_config_snapshot
from bandori_core.config_manager import ConfigManager
from settings_window.pages.tts import TTSPageMixin
from bandori_audio.tts_manager import TTSRequestWorker, TTSTranslationWorker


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
            self.assertFalse(tts_config_snapshot(config)["tts_use_reference_text"])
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
                    self.assertEqual(enabled, tts_config_snapshot(reloaded)["tts_use_reference_text"])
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
            snapshot = tts_config_snapshot(window._cfg)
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

    def test_irodori_reference_request_and_translation_failure(self):
        config = {"tts_preset": "irodori", "tts_language": "Japanese", "emotion_text": "優しく"}
        session = Mock()
        session.post.return_value = Mock(status_code=200, headers={}, content=b"audio")
        with (
            patch("bandori_audio.tts_manager._requests") as requests,
            patch("bandori_audio.tts_manager._translate_to_selected_language", return_value="こんにちは") as translate,
            patch.object(TTSRequestWorker, "_reference_audio_path", return_value="reference.wav"),
            patch.object(TTSRequestWorker, "_apply_qwen_lora") as lora,
        ):
            requests.return_value.Session.return_value = session
            TTSRequestWorker(0, 1, "你好", "character", config).run()
            lora.assert_not_called()
            payload = session.post.call_args.kwargs["json"]
            self.assertEqual("こんにちは", payload["text"])
            self.assertEqual("優しく", payload["emotion_text"])
            self.assertEqual("close", payload["stream_mode"])
            self.assertEqual("reference.wav", payload["refer_wav_path"])
            translate.return_value = ""
            for cls in (TTSTranslationWorker, TTSRequestWorker):
                worker = cls(0, 1, "你好", "character", config)
                errors = []
                worker.error.connect(errors.append)
                if cls is TTSTranslationWorker:
                    worker.translated.connect(lambda *args: self.fail("untranslated text"))
                worker.run()
                self.assertTrue(errors)
            session.post.assert_called_once()

    def test_requests_only_include_reference_text_when_enabled(self):
        for streaming in (True, False):
            for enabled in (None, False, True):
                with self.subTest(streaming=streaming, enabled=enabled):
                    config = {
                        "tts_api_url": "http://tts-reference-test/",
                        "emotion_text": "ignored by Qwen",
                        "tts_language": "Japanese",
                        "tts_translate_to_selected_language": False,
                        "tts_streaming": streaming,
                    }
                    if enabled is not None:
                        config["tts_use_reference_text"] = enabled
                    worker = TTSRequestWorker(0, 1, "こんにちは", "character", config)
                    session = Mock()
                    session.post.return_value = SimpleNamespace(
                        status_code=200, headers={}, content=b"audio",
                        iter_content=lambda **kwargs: iter([b"audio"]), close=lambda: None,
                    )
                    audio = []
                    errors = []
                    worker.audio_ready.connect(lambda *args: audio.append(args))
                    worker.error.connect(errors.append)
                    with patch("bandori_audio.tts_manager._requests", return_value=SimpleNamespace(Session=lambda: session)), \
                         patch.object(worker, "_reference_audio_path", return_value="reference.wav"), \
                         patch.object(worker, "_reference_prompt_text", return_value="参照テキスト") as reference_text, \
                         patch.object(worker, "_apply_qwen_lora"):
                        worker.run()
                    payload = session.post.call_args.kwargs["json"]
                    self.assertNotIn("emotion_text", payload)
                    self.assertEqual("reference.wav", payload["refer_wav_path"])
                    self.assertEqual("こんにちは", payload["text"])
                    self.assertEqual("normal" if streaming else "close", payload["stream_mode"])
                    if enabled:
                        self.assertEqual("参照テキスト", payload["prompt_text"])
                        reference_text.assert_called_once_with("Japanese")
                    else:
                        self.assertNotIn("prompt_text", payload)
                        reference_text.assert_not_called()
                    self.assertEqual([], errors)
                    self.assertEqual(1, len(audio))

    def test_enabled_request_uses_selected_character_reference_text(self):
        with tempfile.TemporaryDirectory() as directory:
            reference_dir = Path(directory) / "audio_reference"
            reference_dir.mkdir()
            (reference_dir / "dialog.json").write_text(
                '{"current": "current text", "selected": "selected text"}', encoding="utf-8")
            worker = TTSRequestWorker(0, 1, "text", "current", {
                "tts_use_reference_text": True, "tts_reference_character": "selected",
            })
            with patch("bandori_audio.tts_manager.app_base_dir", return_value=Path(directory)):
                self.assertEqual("selected text", worker._reference_prompt_text("Japanese"))
                self.assertEqual("", worker._reference_prompt_text("Chinese"))
                self.assertEqual("", worker._reference_prompt_text("English"))


if __name__ == "__main__":
    unittest.main()
