"""Character persona editor interactions with isolated local presets."""

import os
import threading
import time
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from bandori_core.character_persona_manager import (
    CHARACTER_PERSONA_ACTIVE_KEY,
    CHARACTER_PERSONA_PRESETS_KEY,
)
from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.constants import InfoBar
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(InfoBar, "success", Mock())
    monkeypatch.setattr(InfoBar, "error", Mock())
    monkeypatch.setattr(InfoBar, "warning", Mock())
    monkeypatch.setattr(QMessageBox, "question", Mock(return_value=QMessageBox.StandardButton.No))
    monkeypatch.setattr(QMessageBox, "warning", Mock(return_value=QMessageBox.StandardButton.No))
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"),
        show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("character_persona")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def wait_for_preview(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


def test_persona_preview_keeps_one_reader_and_rechecks_reselected_character(panel, monkeypatch):
    wait_for_preview(lambda: panel._persona_preview_worker is None)
    entered, release = threading.Event(), threading.Event()
    calls, previews = [], []
    gui = threading.get_ident()

    def read(character):
        calls.append((character, threading.get_ident()))
        if len(calls) == 1:
            entered.set()
            release.wait(5)
            return "stale"
        return "reloaded"

    monkeypatch.setattr("settings_window.pages.character_persona.default_character_persona_prompt", read)
    selector = panel._character_persona_character
    original = selector.currentIndex()
    key = panel._character_persona_character_key()
    reader = panel._character_persona_default_preview
    reader.textChanged.connect(lambda: previews.append(reader.toPlainText()))
    try:
        panel._reload_character_persona_for_current_character()
        wait_for_preview(entered.is_set)
        assert calls[0][1] != gui
        worker = panel._persona_preview_worker
        selector.setCurrentIndex((original + 1) % selector.count())
        assert panel._character_persona_character_key() != key
        assert reader.toPlainText() == ""
        selector.setCurrentIndex(original)
        assert panel._persona_preview_worker is worker and len(calls) == 1
    finally:
        release.set()
    wait_for_preview(lambda: panel._persona_preview_worker is None)
    assert [character for character, _ in calls] == [key, key]
    assert "stale" not in previews and reader.toPlainText() == "reloaded"


def test_closing_during_persona_preview_retires_worker_and_drops_pending_request(panel, monkeypatch):
    wait_for_preview(lambda: panel._persona_preview_worker is None)
    entered, release = threading.Event(), threading.Event()

    def read(character):
        entered.set()
        release.wait(5)
        return "late"

    request = Mock(side_effect=read)
    monkeypatch.setattr("settings_window.pages.character_persona.default_character_persona_prompt", request)
    try:
        panel._reload_character_persona_for_current_character()
        wait_for_preview(entered.is_set)
        panel._reload_character_persona_for_current_character()
        panel.close()
        assert panel._persona_preview_worker is None and panel._persona_preview_pending is None
    finally:
        release.set()
    wait_for_preview(lambda: not panel._settings_threads and not panel._close_waiting_for_workers)
    assert request.call_count == 1
    assert panel._character_persona_default_preview.toPlainText() != "late"


def test_persona_create_copy_switch_and_confirm_delete(panel, tmp_path):
    character = panel._character_persona_character_key()
    preview = panel._character_persona_default_preview
    assert preview.isReadOnly()
    assert not panel._character_persona_delete.isEnabled()
    panel._character_persona_save.click()
    InfoBar.warning.assert_called_once()
    panel._character_persona_prompt.setPlainText("# Sample\nFirst")
    panel._character_persona_save.click()
    assert panel._character_persona_title.text() == "Sample"
    first = panel._character_persona_preset_id()
    panel._character_persona_prompt.setPlainText("Second")
    panel._character_persona_save_new.click()
    combo = panel._character_persona_preset
    assert combo.count() == 3 and combo.itemText(1) != combo.itemText(2)
    assert panel._character_persona_preset_id() != first
    QTest.keyClick(combo, Qt.Key.Key_Up)
    assert panel._character_persona_preset_id() == first
    assert panel._cfg.get(CHARACTER_PERSONA_ACTIVE_KEY)[character] == first
    assert panel._character_persona_prompt.toPlainText() == "# Sample\nFirst"
    panel._character_persona_prompt.setPlainText("Updated")
    panel._character_persona_prompt.insertPlainText("An ")
    panel._character_persona_save.click()
    assert combo.count() == 3 and panel._character_persona_preset_id() == first
    presets = panel._cfg.get(CHARACTER_PERSONA_PRESETS_KEY)[character]
    assert {item["id"]: item["prompt"] for item in presets}[first] == "An Updated"
    assert panel._character_persona_prompt.textCursor().position() == 3
    panel._character_persona_delete.click()
    assert combo.count() == 3
    QMessageBox.warning.return_value = QMessageBox.StandardButton.Yes
    panel._character_persona_delete.click()
    assert combo.count() == 2 and not panel._character_persona_preset_id()
    saved = ConfigManager(tmp_path / "settings.json")
    assert not saved.get(CHARACTER_PERSONA_ACTIVE_KEY).get(character)
    assert saved.get(CHARACTER_PERSONA_PRESETS_KEY)[character][0]["prompt"] == "Second"


def test_persona_keep_draft_on_cancel_or_save_failure(panel, monkeypatch):
    character = panel._character_persona_character
    prompt = panel._character_persona_prompt
    preset = panel._character_persona_preset
    prompt.setPlainText("Original")
    panel._character_persona_save.click()
    original_character = character.currentData()
    original_id = preset.currentData()
    prompt.setPlainText("Draft")
    character.setCurrentIndex((character.currentIndex() + 1) % character.count())
    assert character.currentData() == original_character
    preset.setCurrentIndex(0)
    assert preset.currentData() == original_id and prompt.toPlainText() == "Draft"
    assert QMessageBox.question.call_count == 2
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(panel._cfg, "save", Mock(return_value=False))
    preset.setCurrentIndex(0)
    assert preset.currentData() == original_id
    assert panel._cfg.get(CHARACTER_PERSONA_ACTIVE_KEY)[original_character] == original_id
    panel._character_persona_save.click()
    assert panel._cfg.get(CHARACTER_PERSONA_PRESETS_KEY)[original_character][0]["prompt"] == "Original"
    assert prompt.toPlainText() == "Draft"
    assert InfoBar.error.call_count == 2


def test_persona_import_protects_draft_and_merges_readable_files_in_order(panel, tmp_path, monkeypatch):
    files = [tmp_path / name for name in ("b.md", "a.txt", "unreadable.txt")]
    files[0].write_text("second", encoding="utf-8")
    files[1].write_text("first", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", Mock(return_value=([str(f) for f in files], "")))
    title = panel._character_persona_title
    prompt = panel._character_persona_prompt
    title.setText("Draft")
    panel._character_persona_import.click()
    assert title.text() == "Draft" and not prompt.toPlainText()
    QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
    panel._character_persona_import.click()
    InfoBar.warning.assert_called_once()
    assert title.text() == tr("SettingsWindow.character_persona_import_name", name="a", count=1)
    assert prompt.toPlainText() == "# a.txt\n\nfirst\n\n# b.md\n\nsecond"
    assert not panel._cfg.get(CHARACTER_PERSONA_ACTIVE_KEY)
    assert panel._character_persona_status.text() == tr(
        "SettingsWindow.character_persona_unsaved_count", count=len(prompt.toPlainText())
    )
