"""Character persona editor interactions with isolated local presets."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from bandori_core.character_persona_manager import (
    CHARACTER_PERSONA_ACTIVE_KEY,
    CHARACTER_PERSONA_PRESETS_KEY,
    active_character_persona_prompt,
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
    assert active_character_persona_prompt(panel._cfg, character) == "# Sample\nFirst"
    panel._character_persona_prompt.setPlainText("Updated")
    panel._character_persona_prompt.insertPlainText("An ")
    panel._character_persona_save.click()
    assert combo.count() == 3 and panel._character_persona_preset_id() == first
    assert active_character_persona_prompt(panel._cfg, character) == "An Updated"
    assert panel._character_persona_prompt.textCursor().position() == 3
    panel._character_persona_delete.click()
    assert combo.count() == 3
    QMessageBox.warning.return_value = QMessageBox.StandardButton.Yes
    panel._character_persona_delete.click()
    assert combo.count() == 2 and not panel._character_persona_preset_id()
    saved = ConfigManager(tmp_path / "settings.json")
    assert not active_character_persona_prompt(saved, character)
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
    assert active_character_persona_prompt(panel._cfg, original_character) == "Original"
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
