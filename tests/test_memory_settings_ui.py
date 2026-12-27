"""Interaction tests for the memory editor, relationship guide and conversation album."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import current_language, set_language, tr
from bandori_models.model_manager import ModelManager
from settings_window.constants import GLOBAL_MEMORY_CHARACTER, PushButton, user_key_from_config
from settings_window.pages import memory
from settings_window.setting_cards import SettingsGroup
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    previous = current_language()
    set_language("en_US")
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    monkeypatch.setattr(memory, "InfoBar", Mock())
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "test.json"), show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    app.processEvents()
    window._model_manager._characters = {"kasumi": {"display": "Kasumi"}}
    db = window._memory_db = Mock()
    db.get_relationship_state.return_value = {
        "affection": 70, "trust": 60, "familiarity": 50, "mood": "happy", "mood_intensity": 75,
    }
    db.get_character_memories.return_value = [
        {"id": 71, "kind": "preference", "content": "<b>Plain text</b>", "importance": 63},
        {"id": 72, "kind": "note", "content": "Second", "importance": 84},
    ]
    db.get_character_recent_messages.return_value = []
    db.get_character_memories_by_kind.return_value = []
    db.get_character_conversation_chain.return_value = []
    db.get_character_album_days.return_value = []
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    set_language(previous)


def test_character_drafts_and_global_preferences_stay_separate(panel):
    panel._page_scroll.setFixedWidth(410)
    panel._on_nav_selected("memory")
    QTest.qWait(35)
    combo = panel._memory_kind_combo
    assert combo.geometry().right() < combo.parentWidget().width()
    assert panel._memory_affection_bar.value() == 70
    row, check = panel._memory_row_widgets[71]
    label = row.findChild(QLabel, "memoryRowContent")
    assert label.textFormat() == Qt.TextFormat.PlainText
    QTest.keyClick(row, Qt.Key.Key_Return)
    assert not check.isChecked()
    assert panel._memory_content.toPlainText() == "<b>Plain text</b>"
    panel._memory_content.setPlainText("edited")
    panel._memory_importance_slider.setValue(88)
    panel._on_nav_selected("relationship_guide")
    panel._on_nav_selected("memory")
    assert panel._memory_content.toPlainText() == "edited"
    assert panel._memory_importance_slider.value() == 88
    user = user_key_from_config(panel._cfg)
    db = panel._memory_db
    panel._memory_save_btn.click()
    db.update_character_memory.assert_called_once_with(71, "kasumi", user, "preference", "edited", 88)
    db.add_character_memory.assert_not_called()

    db.get_character_memories.return_value = []
    panel._memory_character_combo.setCurrentIndex(0)
    assert panel._memory_status_panel.isHidden() and panel._memory_global_hint.isVisible()
    assert not panel._memory_content.toPlainText()
    assert not panel._memory_delete_btn.isEnabled()
    panel._memory_content.setPlainText("shared")
    db.add_character_memory.return_value = 99
    panel._save_memory_item()
    db.add_character_memory.assert_called_once_with(GLOBAL_MEMORY_CHARACTER, user, "profile", "shared", 70)


def test_memory_deletion_requires_confirmation_and_protects_unrelated_draft(panel, monkeypatch):
    panel._on_nav_selected("memory")
    panel._load_memory_item(71)
    panel._memory_content.setPlainText("draft")
    panel._memory_row_widgets[72][1].setChecked(True)
    assert panel._memory_select_all_check.checkState() == Qt.CheckState.PartiallyChecked
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", confirm)
    panel._memory_delete_btn.click()
    panel._memory_batch_delete_btn.click()
    db = panel._memory_db
    db.delete_character_memory.assert_not_called()
    db.delete_character_memories.assert_not_called()
    assert confirm.call_count == 2
    assert all(call.args[-1] == QMessageBox.StandardButton.No for call in confirm.call_args_list)
    confirm.return_value = QMessageBox.StandardButton.Yes
    db.delete_character_memories.return_value = 1
    db.get_character_memories.return_value = db.get_character_memories.return_value[:1]
    panel._memory_batch_delete_btn.click()
    db.delete_character_memories.assert_called_once_with({72}, "kasumi", user_key_from_config(panel._cfg))
    assert panel._memory_content.toPlainText() == "draft"
    panel._memory_delete_btn.click()
    db.delete_character_memory.assert_called_once_with(71, "kasumi", user_key_from_config(panel._cfg))
    assert not panel._memory_content.toPlainText()


def test_guide_and_commands_are_keyboard_accessible(panel):
    panel._on_nav_selected("relationship_guide")
    topics = panel._pages["relationship_guide"].findChildren(SettingsGroup)
    assert len(topics) == 7 and topics[0].body.isVisible()
    for topic in topics[1:]:
        assert topic.summary.text() and not topic.body.isVisible()
        QTest.keyClick(topic.toggle, Qt.Key.Key_Return)
        assert topic.body.isVisible() and topic.body.findChild(QLabel).text()
    panel._on_nav_selected("memory")
    commands = next(group for group in panel._pages["memory"].findChildren(SettingsGroup) if group.toggle)
    QTest.keyClick(commands.toggle, Qt.Key.Key_Space)
    assert commands.body.isVisible()
    assert {label.text() for label in commands.body.findChildren(QLabel)} == {
        tr("SettingsWindow.memory_command_" + command) for command in
        ("memory", "status", "remember", "forget", "affection", "trust", "familiarity", "mood")
    }


def test_album_reloads_downloaded_characters_and_keeps_conversation_metadata(panel):
    panel._model_manager._characters.clear()
    panel._on_nav_selected("memory_album")
    assert panel._memory_album_download.isVisible()
    panel._model_manager._characters = {"kasumi": {"display": "Kasumi"}}
    db = panel._memory_db
    db.get_character_recent_messages.return_value = [
        {"role": "user", "content": "practice", "created_at": "2026-01-10 13:05"},
    ]
    db.get_character_memories_by_kind.return_value = [{"content": f"quote {i}"} for i in range(13)]
    db.get_character_conversation_chain.return_value = [
        {"source": "private", "preview": "abc", "message_count": 9, "created_at": "2026-01-10 09:10"},
    ]
    db.get_character_album_days.return_value = [
        {"day": "2026-01-10", "memory_count": 3, "favorite_count": 2, "message_count": 44},
    ]
    panel._refresh_memory_album_page()
    assert not panel._memory_album_download.isVisible()
    db.get_character_recent_messages.assert_called_once_with(
        "kasumi", user_key_from_config(panel._cfg), limit=28, character_aliases=["kasumi", "Kasumi"],
    )
    assert "practice" in panel._memory_album_summary_label.text()
    favorites = panel._memory_album_favorites_panel
    favorites.setExpanded(True)
    more = favorites.body.findChild(PushButton)
    assert more.isVisible()
    more.click()
    QApplication.processEvents()
    assert any(label.isVisible() and label.text() == "quote 12" for label in favorites.body.findChildren(QLabel))
    for group, expected in (
        (panel._memory_album_chain_panel, tr("SettingsWindow.memory_album_private_source")),
        (panel._memory_album_timeline_panel, tr("SettingsWindow.memory_album_day_meta", count=44, memories=3, favorites=2)),
    ):
        group.setExpanded(True)
        assert any(expected in label.text() for label in group.body.findChildren(QLabel))
