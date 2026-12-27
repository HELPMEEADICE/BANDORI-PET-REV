"""TTS preset, settings and preview interactions without network or audio devices."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bandori_audio import tts_manager
from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.pages import tts
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(tts, "app_base_dir", lambda: tmp_path)
    for folder in ("audio_reference", "revue_starlight_audio_reference"):
        directory = tmp_path / folder
        directory.mkdir()
        (directory / "sample.wav").touch()
    panel = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"),
        show_launch=False,
    )
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    panel._on_nav_selected("tts")
    app.processEvents()
    yield panel
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_tts_keyboard_presets_and_collapsed_parameters(window, tmp_path):
    presets = window._tts_preset
    window._tts_language.setCurrentIndex(2)
    window._tts_translate_to_selected_language.setChecked(False)
    QTest.keyClick(presets.widget("qwen3"), Qt.Key.Key_Right)
    assert presets.currentRouteKey() == "irodori"
    assert window._tts_preset_hint.text() == tr("SettingsWindow.tts_irodori_hint")
    assert window._tts_language.currentData() == "Japanese"
    assert not window._tts_language.isEnabled()
    assert not window._tts_translate_to_selected_language.isEnabled()
    QTest.keyClick(presets.widget("irodori"), Qt.Key.Key_Left)
    assert window._tts_language.currentData() == "English"
    assert not window._tts_translate_to_selected_language.isChecked()
    assert window._tts_reference_character.count() == 2
    window._tts_reference_character.setCurrentIndex(1)
    window._tts_parameters.setExpanded(True)
    window._tts_temperature.setText("1,25")
    window._tts_streaming.setChecked(False)
    window._tts_parameters.setExpanded(False)
    assert window._save_tts_config(show_info=False)
    assert "1.25" in window._tts_parameters.summary.text()
    saved = ConfigManager(tmp_path / "settings.json")
    assert saved.get("tts_temperature") == 1.25
    assert not saved.get("tts_streaming")
    assert saved.get("tts_reference_character") == "sample"


class _Player(QObject):
    error = Signal(str)
    playback_finished = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.enqueue = Mock()
        self.stop = Mock()


class _Request(QObject):
    audio_ready = Signal(int, int, bytes, str)
    error = Signal(str)
    finished = Signal()

    def __init__(self, sequence, generation, text, character, config, parent):
        super().__init__(parent)
        self.text = text
        self.character = character
        self.start = Mock()


def test_preview_uses_sample_and_restores_button_after_playback(window, monkeypatch):
    monkeypatch.setattr(tts, "_ensure_settings_tts_available", lambda: True)
    monkeypatch.setattr(tts_manager, "TTSPlayer", _Player)
    monkeypatch.setattr(tts_manager, "TTSRequestWorker", _Request)
    window._tts_reference_character.setCurrentIndex(1)
    button = window._tts_test_button
    button.click()
    request = window._tts_test_worker
    request.start.assert_called_once()
    assert request.text == window._tts_test_text.placeholderText()
    assert request.character == "sample"
    assert not button.isEnabled() and button.text() == tr("SettingsWindow.tts_test_running")
    request.audio_ready.emit(0, 0, b"sample", "wav")
    window._tts_test_player.enqueue.assert_called_once_with(b"sample", "wav")
    request.finished.emit()
    assert not button.isEnabled()
    window._tts_test_player.playback_finished.emit()
    assert button.isEnabled() and button.text() == tr("SettingsWindow.tts_test_button")
