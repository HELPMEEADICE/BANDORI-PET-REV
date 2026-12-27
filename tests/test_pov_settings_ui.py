"""POV settings interactions using isolated profiles and no installed models."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from bandori_core.config_manager import ConfigManager
from bandori_models.model_manager import ModelManager
from settings_window.constants import InfoBar
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(InfoBar, "success", Mock())
    config = ConfigManager(tmp_path / "pov.json")
    config.sync_active_user_profile("Alex", "#4caf50", "")
    config.update({"pov_mode": "role", "pov_role_character": "b"})
    models = ModelManager(discover_models=False)
    models._characters = {"a": {"display": "Alice"}, "b": {"display": "Blair"}}
    window = SettingsWindow(models, config_manager=config, show_launch=False)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("pov")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_role_name_does_not_replace_profile_or_drafts(panel, tmp_path):
    role = panel._pov_role_character
    assert role.parentWidget().rect().contains(role.geometry())
    assert role.currentData() == "b" and panel._user_name.text() == "Blair"
    assert not panel._user_name.isEnabled()
    panel._load_llm_config()
    QTest.keyClick(role, Qt.Key.Key_Up)
    assert panel._user_name.text() == "Alice"
    panel._pov_save_btn.click()
    saved = ConfigManager(tmp_path / "pov.json")
    assert saved.active_user_profile()["name"] == "Alex"
    assert saved.get("pov_role_character") == "a"
    mode = panel._pov_mode
    mode.setCurrentIndex(mode.findData("off"))
    assert panel._user_name.text() == "Alex"
    panel._user_name.setText("Draft")
    mode.setCurrentIndex(mode.findData("custom"))
    assert panel._pov_personas.toggle.isChecked()
    panel._pov_custom_prompt.setPlainText("My draft")
    for key in ("off", "custom", "role", "custom"):
        mode.setCurrentIndex(mode.findData(key))
        assert panel._user_name.text() == ("Alice" if key == "role" else "Draft")
        assert panel._pov_custom_prompt.toPlainText() == "My draft"
    panel._user_name.clear()
    mode.setCurrentIndex(mode.findData("role"))
    mode.setCurrentIndex(mode.findData("off"))
    assert not panel._user_name.text()


def test_same_title_personas_and_confirmed_deletion_retain_editor_text(panel, monkeypatch):
    panel._pov_personas.setExpanded(True)
    editor = panel._pov_custom_prompt
    combo = panel._pov_persona_combo
    for draft in ("Fan\nFirst", "Fan\nSecond"):
        editor.setPlainText(draft)
        panel._save_persona_btn.click()
    assert combo.count() == 3 and combo.itemText(1) != combo.itemText(2)
    combo.setCurrentIndex(1)
    assert editor.toPlainText() == "Fan\nFirst"
    assert panel._pov_mode.currentData() == "role"
    confirm = Mock(side_effect=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "exec", confirm)
    panel._delete_persona_btn.click()
    assert combo.count() == 3
    panel._delete_persona_btn.click()
    assert combo.count() == 2 and combo.itemData(1) == "Fan\nSecond"
    assert editor.toPlainText() == "Fan\nFirst"
    assert not panel._delete_persona_btn.isEnabled()
    combo.setCurrentIndex(1)
    monkeypatch.setattr(panel._cfg, "save", Mock(return_value=False))
    monkeypatch.setattr(InfoBar, "error", Mock())
    editor.setPlainText("Unsaved")
    panel._save_persona_btn.click()
    assert InfoBar.error.called
    assert panel._cfg.get("pov_custom_prompt") == "Fan\nSecond"
    assert len(panel._cfg.get("pov_custom_personas")) == 1
    assert editor.toPlainText() == "Unsaved"


def test_profile_actions_and_avatar_palette(panel, monkeypatch):
    assert not panel._delete_user_profile_btn.isEnabled()
    panel._new_user_profile_btn.click()
    assert panel._user_name.text() == "Blair"
    panel._pov_mode.setCurrentIndex(panel._pov_mode.findData("off"))
    panel._user_name.setText("Morgan")
    assert len(panel._avatar_color_btns) == 8
    color = panel._avatar_color_btns[2]
    assert color.accessibleName()
    QTest.keyClick(color, Qt.Key.Key_Space)
    panel._save_user_profile_btn.click()
    profile = panel._cfg.active_user_profile()
    assert profile["name"] == "Morgan"
    assert profile["avatar_color"] == color.property("avatar_color")
    assert sum(b.isChecked() for b in panel._avatar_color_btns) == 1
    assert panel._user_profile_combo.count() == 2
    panel._user_profile_combo.setCurrentIndex(0)
    assert panel._user_name.text() == "Alex"
    panel._user_profile_combo.setCurrentIndex(1)
    assert panel._user_name.text() == "Morgan"
    confirm = Mock(side_effect=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "exec", confirm)
    panel._delete_user_profile_btn.click()
    assert panel._user_profile_combo.count() == 2
    panel._delete_user_profile_btn.click()
    assert panel._user_profile_combo.count() == 1
    assert panel._user_name.text() == "Alex"
