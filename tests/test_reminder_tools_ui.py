"""Exercise the settings forms with no running reminder, capture or MCP services."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from bandori_core.config_manager import ConfigManager
from bandori_models.model_manager import ModelManager
from settings_window.constants import (
    ALARM_CONFIG_KEY, CARE_DESKTOP_STATES, InfoBar, POMODORO_CONFIG_KEY,
    PROACTIVE_COMPANION_CONFIG_KEY, PushButton, SwitchButton,
)
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr("settings_window.motion.can_animate", lambda _: False)
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"), show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_custom_alarm_and_pomodoro_list_actions(panel, monkeypatch):
    monkeypatch.setattr(panel, "_save_reminder_config", Mock(return_value=True))
    monkeypatch.setattr(InfoBar, "success", Mock())
    panel._on_nav_selected("reminders")
    repeat = panel._alarm_repeat_combo
    repeat.setCurrentIndex(repeat.findData("custom"))
    assert panel._alarm_weekday_widget.isVisible()
    for day in (1, 5):
        panel._alarm_weekday_checks[day].setChecked(True)
    panel._alarm_description.setText("Rehearsal")
    panel._pomodoro_repeat_count.setValue(3)
    repeat.setCurrentIndex(0)
    assert panel._alarm_weekday_widget.isHidden()
    repeat.setCurrentIndex(repeat.findData("custom"))
    assert panel._add_alarm_from_form()
    assert panel._add_pomodoro_from_form()
    alarm = panel._cfg.get(ALARM_CONFIG_KEY)[0]
    assert alarm["repeat_days"] == [1, 5] and alarm["description"] == "Rehearsal"
    assert panel._cfg.get(POMODORO_CONFIG_KEY)[0]["repeat_count"] == 3
    panel._alarm_list_layout.itemAt(0).widget().findChild(SwitchButton).setChecked(False)
    assert not panel._cfg.get(ALARM_CONFIG_KEY)[0]["enabled"]
    for rows in (panel._alarm_list_layout, panel._pomodoro_list_layout):
        rows.itemAt(0).widget().findChild(PushButton).click()
    assert not panel._cfg.get(ALARM_CONFIG_KEY) and not panel._cfg.get(POMODORO_CONFIG_KEY)


def test_proactive_interval_persists_when_folded(panel):
    panel._on_nav_selected("reminders")
    panel._proactive_enabled_switch.setChecked(True)
    assert panel._proactive_group.toggle.isChecked()
    key, row = next((k, v) for k, v in panel._proactive_item_widgets.items() if v["schedule_type"] == "interval")
    row["enabled"].setChecked(False)
    assert not row["primary"].isEnabled()
    row["enabled"].setChecked(True)
    row["primary"].setValue(110)
    assert row["primary"].isEnabled() and "110" in row["subtitle"].text()
    panel._proactive_group.setExpanded(False)
    assert panel._proactive_save_timer.isActive()
    panel._proactive_save_timer.stop()
    panel._save_proactive_controls_now()
    saved = panel._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY)
    item = next(item for item in saved["items"] if item["id"] == key)
    assert saved["enabled"] and item["enabled"] and item["interval_minutes"] == 110


def test_reveal_target_matches_adaptive_rows_after_hidden_resize(panel, monkeypatch):
    panel._on_nav_selected("reminders")
    group = panel._proactive_group
    reveal = group._panel
    animation = reveal.animation
    monkeypatch.setattr("settings_window.motion.can_animate", lambda _: True)
    targets = []
    for width in (662, 410, 662):
        panel._page_scroll.setFixedWidth(width)
        QApplication.processEvents()
        group.setExpanded(True)
        animation.pause()
        animation.setCurrentTime(animation.duration() // 2)
        target = group.body.minimumHeight()
        assert 0 < reveal.height() < target
        animation.setCurrentTime(animation.duration())
        QTest.qWait(20)
        assert reveal.height() == target
        targets.append(target)
        group.setExpanded(False)
        animation.setCurrentTime(0)
        assert reveal.isHidden()
    assert targets[0] == targets[2] < targets[1]


def test_screen_privacy_summary_and_care_rule_drafts(panel):
    panel._on_nav_selected("mcp_computer")
    panel._screen_options.setExpanded(True)
    panel._screen_awareness_max_width.setValue(1600)
    panel._screen_awareness_include_window_title.setChecked(True)
    panel._screen_options.setExpanded(False)
    assert panel._screen_options.summary.property("privacySensitive")
    assert "1600" in panel._screen_options.summary.text()
    panel._care_rules_drawer.setExpanded(True)
    assert set(panel._care_policy_rule_widgets) == set(CARE_DESKTOP_STATES)
    rule = panel._care_policy_rule_widgets["gaming"]
    rule["mode"].setCurrentIndex(rule["mode"].findData("quiet"))
    rule["cooldown_multiplier"].setCurrentIndex(rule["cooldown_multiplier"].findData(4.0))
    rule["allow_screen_awareness"].setChecked(False)
    panel._care_rules_drawer.setExpanded(False)
    panel._care_draft_timer.stop()
    draft = panel._care_policy_draft()["state_rules"]["gaming"]
    assert draft["mode"] == "quiet" and draft["cooldown_multiplier"] == 4.0
    assert not draft["allow_screen_awareness"]


def test_tool_drawers_reveal_invalid_json_and_keep_warning_visible(panel, monkeypatch):
    error = Mock()
    monkeypatch.setattr(InfoBar, "error", error)
    panel._on_nav_selected("mcp_computer")
    panel._computer_use_enabled.setChecked(True)
    assert panel._computer_permissions.toggle.isChecked()
    panel._computer_permissions.setExpanded(False)
    assert panel.findChild(QWidget, "mcpRiskPanel").isVisible()
    panel._llm_mcp_enabled.setChecked(True)
    assert panel._mcp_servers_drawer.toggle.isChecked()
    panel._llm_mcp_servers_text.setPlainText("{")
    panel._mcp_servers_drawer.setExpanded(False)
    assert not panel._save_mcp_computer_config(show_info=False)
    error.assert_called_once()
    assert panel._mcp_servers_drawer.toggle.isChecked()
    assert not panel._cfg.get("computer_use_enabled")
