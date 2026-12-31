"""TTS preset, settings and preview interactions without network or audio devices."""

import io
import json
import os
import time
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bandori_core.runtime_client import RuntimeClient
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


def spin(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline
        QCoreApplication.processEvents()
        time.sleep(0.005)


def test_preview_uses_sample_and_restores_button_after_playback(window, monkeypatch):
    output = io.BytesIO()
    runtime = RuntimeClient(output, lambda _: None)
    monkeypatch.setattr(window, "_runtime_client", runtime, raising=False)
    monkeypatch.setattr(tts.InfoBar, "success", Mock())
    monkeypatch.setattr(tts.InfoBar, "error", Mock())
    try:
        window._tts_reference_character.setCurrentIndex(1)
        button = window._tts_test_button
        button.click()
        request = window._tts_test_worker
        spin(lambda: output.getvalue().endswith(b"\n"))
        frame = json.loads(output.getvalue().split(b"\t", 1)[1])
        assert frame["method"] == "audio.test_speech"
        assert frame["params"]["text"] == window._tts_test_text.placeholderText()
        assert frame["params"]["character"] == "sample"
        cfg = frame["params"]["config"]
        assert cfg["tts_reference_character"] == "sample"
        assert "tts_qwen_settings" not in cfg and "tts_enabled" not in cfg
        assert not button.isEnabled() and button.text() == tr("SettingsWindow.tts_test_running")
        assert request.isRunning()

        def send(**fields):
            runtime.receive("RUNTIME\t" + json.dumps(dict(version=1, **fields)))

        send(id=frame["id"] + 1, event="audio.started")
        QTest.qWait(70)
        assert not tts.InfoBar.success.called
        send(id=frame["id"], event="audio.started")
        spin(lambda: tts.InfoBar.success.called)
        assert not button.isEnabled()
        send(id=frame["id"], event="audio.started")
        send(id=frame["id"], result=True)
        spin(lambda: button.isEnabled())
        assert button.text() == tr("SettingsWindow.tts_test_button")
        assert window._tts_test_worker is None
        send(id=frame["id"], event="audio.started")
        tts.InfoBar.success.assert_called_once()
        tts.InfoBar.error.assert_not_called()
    finally:
        runtime.close()


def test_closing_settings_cancels_active_preview_and_drops_late_playback(window, monkeypatch):
    output = io.BytesIO()
    runtime = RuntimeClient(output, lambda _: None)
    monkeypatch.setattr(window, "_runtime_client", runtime, raising=False)
    monkeypatch.setattr(tts.InfoBar, "success", Mock())
    monkeypatch.setattr(tts.InfoBar, "error", Mock())
    try:
        window._tts_reference_character.setCurrentIndex(1)
        window._tts_test_button.click()
        spin(lambda: output.getvalue().endswith(b"\n"))
        request = window._tts_test_worker
        window.close()
        spin(lambda: not request.isRunning())
        spin(lambda: b"runtime.cancel" in output.getvalue())
        frames = [json.loads(line.split(b"\t", 1)[1]) for line in output.getvalue().splitlines()]
        assert [frame["method"] for frame in frames] == ["audio.test_speech", "runtime.cancel"]
        key = frames[0]["id"]
        assert frames[1]["params"]["id"] == key
        runtime.receive("RUNTIME\t" + json.dumps(dict(version=1, id=key, event="audio.started")))
        runtime.receive("RUNTIME\t" + json.dumps(dict(version=1, id=key, error={"code": "cancelled"})))
        QCoreApplication.processEvents()
        tts.InfoBar.success.assert_not_called()
        tts.InfoBar.error.assert_not_called()
    finally:
        runtime.close()

def test_deferred_save_admits_one_preview_and_never_starts_it_after_close(window, monkeypatch):
    from settings_window.transactions import ConfigWriter

    output = io.BytesIO()
    runtime = RuntimeClient(output, lambda _: None)
    monkeypatch.setattr(window, "_runtime_client", runtime, raising=False)
    writer = window._config_writer = ConfigWriter(window, window._cfg, runtime)
    preview = Mock(side_effect=AssertionError("late preview"))
    monkeypatch.setattr("bandori_audio.preview.SpeechPreview", preview)
    try:
        window._tts_reference_character.setCurrentIndex(1)
        window._tts_test_button.click()
        assert not window._tts_test_button.isEnabled()
        window._test_tts()
        spin(lambda: output.getvalue().endswith(b"\n"))
        frame = json.loads(output.getvalue().split(b"\t", 1)[1])
        assert frame["method"] == "config.patch" and len(writer._pending) == 1
        window.close()
        assert writer._closed and not writer._pending
        runtime.receive("RUNTIME\t" + json.dumps({"version": 1, "id": frame["id"], "result": {"revision": 1}}))
        QCoreApplication.processEvents()
        preview.assert_not_called()
        assert len(output.getvalue().splitlines()) == 1
    finally:
        writer.close()
        runtime.close()
