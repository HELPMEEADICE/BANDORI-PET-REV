"""Exercise the data page with temporary settings and simulated attachment storage."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from bandori_chat import chat_attachment_manager as attachments
from bandori_core.config_manager import ConfigManager
from bandori_core.data_package import DATA_CATEGORY_ALL, DATA_CATEGORY_SCREEN_AWARENESS, DATA_EXPORT_ORDER
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.constants import InfoBar
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(attachments, "get_chat_attachment_stats", Mock(return_value={"file_count": 0, "total_bytes": 0}))
    monkeypatch.setattr(attachments, "cleanup_chat_attachments", Mock(return_value={
        "deleted_files": 0, "deleted_bytes": 0, "failed_files": 0,
    }))
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"),
        show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("data_management")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_migration_scope_and_backup_actions_remain_independent(panel, monkeypatch):
    combo = panel._data_category_combo
    choices = [combo.itemData(i) for i in range(combo.count())]
    assert set(choices) == (set(DATA_EXPORT_ORDER) - {DATA_CATEGORY_SCREEN_AWARENESS}) | {DATA_CATEGORY_ALL}
    for index, category in enumerate(choices):
        combo.setCurrentIndex(index)
        assert panel._selected_data_category() == category
        assert panel._data_category_detail.text()
        assert panel._data_merge_hint.isVisible() == (category in ("relationship", "all"))
        assert panel._data_security_hint.isVisible() == (category in ("llm", "all"))
    combo.setCurrentIndex(combo.findData(DATA_CATEGORY_ALL))
    assert all(panel._data_category_label(section) in panel._data_section_hint.text() for section in DATA_EXPORT_ORDER)
    for button, method in (
        (panel._data_export_btn, "_export_data_package"),
        (panel._data_import_btn, "_import_data_package"),
        (panel._chat_export_btn, "_export_chat_database"),
        (panel._chat_import_btn, "_import_chat_database"),
    ):
        action = Mock()
        monkeypatch.setattr(panel, method, action)
        button.click()
        action.assert_called_once_with()


def test_attachment_controls_refresh_and_cancel_before_deletion(panel, monkeypatch):
    clear = panel._attachment_files_clear_btn
    assert not clear.isEnabled()
    attachments.get_chat_attachment_stats.return_value = {"file_count": 3, "total_bytes": 2048}
    panel._attachment_files_refresh_btn.click()
    assert clear.isEnabled() and "2.0 KB" in panel._attachment_files_stats.text()
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", confirm)
    clear.click()
    assert confirm.call_args.args[-1] == QMessageBox.StandardButton.No
    attachments.cleanup_chat_attachments.assert_not_called()
    confirm.return_value = QMessageBox.StandardButton.Yes
    attachments.get_chat_attachment_stats.return_value = {"file_count": 0, "total_bytes": 0}
    clear.click()
    attachments.cleanup_chat_attachments.assert_called_once()
    assert not clear.isEnabled()


def test_cleanup_failure_is_visible_and_does_not_claim_all_files_were_removed(panel, monkeypatch):
    attachments.cleanup_chat_attachments.return_value = {"deleted_files": 3, "deleted_bytes": 2048, "failed_files": 1}
    attachments.get_chat_attachment_stats.return_value = {"file_count": 1, "total_bytes": 100}
    monkeypatch.setattr(QMessageBox, "warning", Mock(return_value=QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(InfoBar, "warning", Mock())
    monkeypatch.setattr(InfoBar, "success", Mock())
    panel._clear_chat_attachment_files()
    InfoBar.success.assert_not_called()
    assert InfoBar.warning.call_args.args[1] == tr(
        "SettingsWindow.attachment_files_partial", count=3, size="2.0 KB", failed=1,
    )
    assert panel._attachment_files_clear_btn.isEnabled()


def test_browsing_cleanup_modes_or_failed_save_never_triggers_deletion(panel, monkeypatch):
    combo = panel._attachment_cleanup_mode
    monkeypatch.setattr(combo, "_showComboMenu", Mock())
    QTest.keyClick(combo, Qt.Key.Key_Down)
    combo._showComboMenu.assert_called_once()
    assert combo.currentData() == "manual"
    monkeypatch.setattr(panel._cfg, "save", Mock(return_value=False))
    monkeypatch.setattr(InfoBar, "error", Mock())
    combo.setCurrentIndex(combo.findData("auto"))
    assert InfoBar.error.called and combo.currentData() == "manual"
    assert not panel._attachment_retention_days.isEnabled()
    assert not panel._cfg.get("chat_attachment_auto_cleanup_enabled")
    attachments.cleanup_chat_attachments.assert_not_called()


def test_import_refreshes_retention_without_running_cleanup(panel, tmp_path):
    assert not panel._attachment_retention_days.isEnabled()
    panel._cfg.set("chat_attachment_auto_cleanup_enabled", True)
    panel._cfg.set("chat_attachment_retention_days", 48)
    panel._refresh_after_data_import(SimpleNamespace(sections={"misc"}, patch={}))
    assert panel._attachment_cleanup_mode.currentData() == "auto"
    days = panel._attachment_retention_days
    assert days.isEnabled() and (days.minimum(), days.value(), days.maximum()) == (1, 48, 3650)
    attachments.cleanup_chat_attachments.assert_not_called()
    days.setValue(75)
    days.editingFinished.emit()
    attachments.cleanup_chat_attachments.assert_called_once_with(75)
    assert ConfigManager(tmp_path / "settings.json").get("chat_attachment_retention_days") == 75
