"""Plugin settings tests with an in-memory supervisor and inert UI contributions."""

import os
from unittest.mock import Mock, call

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.pages import plugins
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "test.json"), show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    bridge = window._plugin_bridge = Mock()
    bridge.plugin_admin.return_value = []
    bridge.contributions.return_value = []
    window.show()
    window._on_nav_selected("plugins")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _item(key, name="Sample"):
    return {
        "id": key, "active_version": "1.1", "language": "python", "enabled": True,
        "active": {"manifest": {"name": name}, "scan": {"risk": "high", "signature": {"status": "unsigned"}}},
    }


def _button(card, key):
    return next(button for button in card.findChildren(plugins.PushButton)
                if button.text() == tr("SettingsWindow.plugins_" + key))


def test_offline_recovery_and_long_plugin_header(panel):
    bridge = panel._plugin_bridge
    bridge.plugin_admin.assert_called_once_with("list", {}, timeout_ms=120_000)
    assert panel._plugins_hint.text() == tr("SettingsWindow.plugins_empty")
    bridge.connect.return_value = False
    panel._refresh_plugins_page()
    assert panel._plugins_hint.text() == tr("SettingsWindow.plugins_supervisor_unavailable")
    bridge.connect.return_value = True
    key, title = "org.example." + "longname" * 15, "<b>LongPlugin</b>" * 10
    bridge.plugin_admin.return_value = [dict(_item(key, title), pending_restart=True, execution="native")]
    # Offscreen Qt uses a wider fallback font than Windows at the same DPI.
    panel._page_scroll.setFixedWidth(480)
    panel._refresh_plugins_page()
    QTest.qWait(100)
    card = panel._plugin_cards[key]
    assert card.toggle.accessibleName() == title and not card.toggle.isChecked()
    heading = card.findChild(plugins.StrongBodyLabel)
    assert heading.accessibleName() == title and heading.text() != title
    assert heading.textFormat() == Qt.TextFormat.PlainText
    assert tr("SettingsWindow.plugins_restart_required") in card.summary.text()
    assert tr("SettingsWindow.plugins_risk_high") in card.summary.text()
    assert card.summary.heightForWidth(card.summary.width()) <= card.summary.height() + 1
    field = card.body.findChild(plugins.LineEdit)
    field.selectAll()
    assert field.isReadOnly() and field.selectedText() == key
    for action in ("check_update", "rollback"):
        button = _button(card, action)
        assert not button.isEnabled() and button.toolTip()


def test_failed_toggle_rolls_back_without_second_rpc_and_refresh_keeps_expansion(panel):
    bridge = panel._plugin_bridge
    sample = _item("demo")
    bridge.plugin_admin.return_value = [sample]
    panel._refresh_plugins_page()
    card = panel._plugin_cards["demo"]
    card.setExpanded(True)
    switch = card.toggle.findChild(plugins.SwitchButton)
    bridge.plugin_admin.reset_mock()
    bridge.plugin_admin.return_value = None
    switch.setChecked(False)
    bridge.plugin_admin.assert_called_once_with(
        "set_enabled", {"plugin_id": "demo", "enabled": False}, timeout_ms=120_000,
    )
    assert switch.isChecked() and switch.isEnabled() and card.toggle.isChecked()
    bridge.plugin_admin.side_effect = [{"ok": True}, [dict(sample, enabled=False)]]
    switch.setChecked(False)
    current = panel._plugin_cards["demo"]
    assert current.toggle.isChecked()
    assert not current.toggle.findChild(plugins.SwitchButton).isChecked()


def test_management_actions_keep_the_correct_plugin(panel, monkeypatch):
    sample = dict(_item("two"), previous_version="1.0")
    sample["active"]["manifest"]["update_url"] = "https://example.invalid"
    actions = {
        "report": ("_show_plugin_report", sample["active"]["scan"]),
        "permissions": ("_edit_plugin_permissions", sample),
        "check_update": ("_plugin_check_update", "two"),
        "rollback": ("_plugin_rollback", "two"),
        "open_data": ("_open_plugin_data", "two"),
        "open_log": ("_open_plugin_log", "two"),
        "uninstall": ("_plugin_uninstall", "two"),
    }
    for method, _ in actions.values():
        monkeypatch.setattr(panel, method, Mock())
    panel._plugin_bridge.plugin_admin.return_value = [_item("one"), sample]
    panel._refresh_plugins_page()
    card = panel._plugin_cards["two"]
    for action, (method, value) in actions.items():
        _button(card, action).click()
        getattr(panel, method).assert_called_once_with(value)


def test_staging_requires_confirmation_and_separate_publisher_trust(panel, monkeypatch):
    admin = Mock()
    monkeypatch.setattr(panel, "_plugin_admin", admin)
    monkeypatch.setattr(panel, "_refresh_plugins_page", Mock())
    monkeypatch.setattr(panel, "_show_plugin_report", Mock())
    confirm = Mock(side_effect=[False, True, False])
    monkeypatch.setattr(panel, "_confirm_plugin", confirm)
    preview = {
        "token": "demo", "manifest": {"name": "Sample", "language": "python", "execution": "native"},
        "report": {"risk": "medium", "signature": {"status": "valid_untrusted", "publisher": "Test"}},
    }
    admin.return_value = preview
    panel._stage_and_confirm("stage_local", {})
    admin.assert_called_with("cancel", {"token": "demo"})
    assert tr("SettingsWindow.plugins_native_warning") in confirm.call_args.args[1]
    panel._stage_and_confirm("stage_local", {})
    admin.assert_called_with("commit", {"token": "demo", "enable": True, "trust_publisher": False})
    preview["report"]["blocked"] = True
    panel._stage_and_confirm("stage_local", {})
    panel._show_plugin_report.assert_called_once_with(preview["report"])
    admin.assert_called_with("cancel", {"token": "demo"})
    assert confirm.call_count == 3


def test_uninstall_keeps_data_unless_separately_confirmed(panel, monkeypatch):
    admin = Mock(return_value=None)
    monkeypatch.setattr(panel, "_plugin_admin", admin)
    yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, "question", Mock(side_effect=[no, yes, no, yes, yes]))
    for _ in range(3):
        panel._plugin_uninstall("example")
    assert admin.call_args_list == [
        call("uninstall", {"plugin_id": "example", "delete_data": False}),
        call("uninstall", {"plugin_id": "example", "delete_data": True}),
    ]


def test_declarative_and_native_settings_keep_values_and_event_ids(panel):
    bridge = panel._plugin_bridge
    bridge.contributions.return_value = [{
        "plugin_id": "demo", "id": "prefs", "spec": {
            "title": "Preferences",
            "children": [{"type": "group", "label": "Options", "children": [
                {"id": "enabled", "type": "switch", "value": True},
                {"id": "choice", "type": "select", "value": 2,
                 "options": [{"label": "Same", "value": 1}, {"label": "Same", "value": 2}]},
                {"id": "amount", "type": "number", "min": 2, "max": 9, "value": 3},
                {"id": "prompt", "type": "input", "value": "draft"},
                {"id": "run", "type": "button", "value": "start"},
            ]}],
        },
    }]
    loader = panel._native_plugin_loader = Mock()
    native = QLabel("Native widget")
    loader.create_widgets.return_value = [native]
    panel._refresh_plugin_declared_ui()
    host = panel._plugin_declared_ui
    loader.create_widgets.assert_called_once_with("settings_page", host)
    assert native.parent() is host
    bridge.notify_event.assert_not_called()
    select = host.findChild(plugins.SettingsNameComboBox)
    assert select.currentData() == 2
    select.setCurrentIndex(0)
    host.findChild(plugins.SwitchButton).setChecked(False)
    host.findChild(plugins.SpinBox).setValue(6)
    edit = next(widget for widget in host.findChildren(plugins.LineEdit) if widget.accessibleName() == "prompt")
    edit.editingFinished.emit()
    next(button for button in host.findChildren(plugins.PushButton) if button.text() == "run").click()
    assert bridge.notify_event.call_args_list == [
        call("ui.changed", {"plugin_id": "demo", "component_id": "prefs", "control_id": key, "value": value})
        for key, value in [("choice", 1), ("enabled", False), ("amount", 6), ("prompt", "draft"), ("run", "start")]
    ]
