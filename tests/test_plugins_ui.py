"""Settings layout, error handling and offscreen integration with the Rust host."""

import os
from unittest.mock import Mock, call

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from plugin_system.bridge import PluginComponentBridge
from plugin_system.paths import plugin_paths
from tests.native_plugin_host import ROOT, NativeHost, wait_until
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

    def respond(method, params, finished, *, timeout_ms):
        if method == "component.contributions.list":
            result = bridge.contributions(params["kind"], params["location"])
        else:
            result = bridge.plugin_admin(method.removeprefix("component.plugins."), params, timeout_ms=timeout_ms)
        finished(result, None)

    bridge.request_async.side_effect = respond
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
    monkeypatch.setattr(panel, "_plugin_admin", lambda method, params, done: done(admin(method, params)))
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
    monkeypatch.setattr(panel, "_plugin_admin", lambda method, params, done: done(admin(method, params)))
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


def test_async_install_grants_controls_and_uninstall_against_rust(panel, tmp_path, monkeypatch):
    plugin_id = "com.bandoripet.example.lua"
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, message: errors.append(message))
    accepted = Mock(return_value=True)
    monkeypatch.setattr(panel, "_confirm_plugin", accepted)
    with NativeHost(plugin_paths(tmp_path / "插件 数据")) as host:
        bridge = panel._plugin_bridge = PluginComponentBridge("settings", panel)
        try:
            assert bridge.connect()
            bridge.contributions_changed.connect(panel._refresh_plugin_declared_ui)
            progress = []
            QTimer.singleShot(0, lambda: progress.append(True))
            panel._stage_and_confirm("stage_local", {"path": str(ROOT / "examples/plugins/lua_managed")})
            assert panel._plugin_action_pending and not accepted.called
            wait_until(lambda: plugin_id in panel._plugin_cards)
            assert progress and accepted.call_count == 1 and not errors
            pid = host.wait_ready(plugin_id)
            assert not any("python" in child.name().lower() for child in host.children())
            assert host.admin("diagnostics")["previews"] == 0

            def switch():
                return next((widget for widget in panel._plugin_declared_ui.findChildren(plugins.SwitchButton)
                             if widget.accessibleName() == "Enable suffix" and widget.isVisible()), None)

            toggle = wait_until(switch)
            assert toggle.isChecked()
            toggle.setChecked(False)
            wait_until(lambda: host.read_storage(plugin_id).get("enabled") is False)
            original, = bridge.plugin_admin("list")
            editor = Mock(return_value=('{"app":{"quit":true}}', True))
            monkeypatch.setattr(plugins.QInputDialog, "getMultiLineText", editor)
            panel._edit_plugin_permissions(original)
            wait_until(lambda: errors)
            assert len(errors) == 1
            assert host.wait_ready(plugin_id) == pid
            assert host.state.plugin(plugin_id)["granted_permissions"] == original["granted_permissions"]
            editor.side_effect = lambda *_args: (_args[3], True)
            panel._edit_plugin_permissions(original)
            wait_until(lambda: not panel._plugin_action_pending)
            assert host.wait_ready(plugin_id) != pid
            wait_until(lambda: switch() and not switch().isChecked())
            card = panel._plugin_cards[plugin_id]
            card.toggle.findChild(plugins.SwitchButton).setChecked(False)
            wait_until(lambda: not panel._plugin_action_pending)
            assert not host.state.plugin(plugin_id)["enabled"]
            assert not host.admin("status")
            panel._plugin_cards[plugin_id].toggle.findChild(plugins.SwitchButton).setChecked(True)
            wait_until(lambda: not panel._plugin_action_pending)
            host.wait_ready(plugin_id)
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            monkeypatch.setattr(QMessageBox, "question", Mock(side_effect=[yes, no]))
            _button(panel._plugin_cards[plugin_id], "uninstall").click()
            wait_until(lambda: not panel._plugin_action_pending and not panel._plugin_cards)
            assert not host.admin("list") and not host.children()
            assert host.read_storage(plugin_id)["enabled"] is False
            assert len(errors) == 1
        finally:
            bridge.close()


def test_close_during_async_stage_drops_pending_confirmation(panel, tmp_path, monkeypatch):
    confirm = Mock()
    error = Mock()
    monkeypatch.setattr(panel, "_confirm_plugin", confirm)
    monkeypatch.setattr(QMessageBox, "critical", error)
    with NativeHost(plugin_paths(tmp_path / "home")) as host:
        bridge = panel._plugin_bridge = PluginComponentBridge("settings", panel)
        assert bridge.connect()
        panel._stage_and_confirm("stage_local", {"path": str(ROOT / "examples/plugins/python_managed")})
        peer = bridge.peer
        assert peer._async
        bridge.close()
        wait_until(lambda: not panel._plugin_action_pending)
        wait_until(lambda: not host.admin("diagnostics")["peers"])
        assert not peer._async
        assert not host.admin("diagnostics")["previews"]
        assert not host.admin("list")
        confirm.assert_not_called()
        error.assert_not_called()
