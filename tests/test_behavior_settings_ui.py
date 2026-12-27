"""Behavior settings retain dependencies, automatic saving and model previews."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_live2d.live2d_click_actions import CLICK_MOTION_NONE, CLICK_MOTION_RANDOM
from bandori_models.model_manager import ModelManager
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    config = ConfigManager(tmp_path / "settings.json")
    config.set("live2d_idle_actions_enabled", False)
    config.set("live2d_random_actions_enabled", True)
    config.set("live2d_mutual_gaze_enabled", False)
    config.set("live2d_head_tracking_enabled", True)
    window = SettingsWindow(ModelManager(discover_models=False), config_manager=config, show_launch=False)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("behavior")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_behavior_dependencies_and_automatic_save(panel, tmp_path):
    changed = []
    panel.settings_changed.connect(changed.append)
    random = panel._behavior_random_actions_switch
    assert random.isChecked() and not random.isEnabled()
    assert random.indicator.accessibleDescription() == tr("SettingsWindow.behavior_random_unavailable")
    QTest.keyClick(panel._behavior_idle_actions_switch.indicator, Qt.Key.Key_Space)
    assert random.isEnabled() and random.isChecked()
    assert random.indicator.accessibleDescription() == tr("SettingsWindow.live2d_random_actions_hint")
    QTest.keyClick(panel._behavior_mutual_gaze_switch.indicator, Qt.Key.Key_Space)
    tracking = panel._behavior_head_tracking_switch
    assert not tracking.isEnabled() and not tracking.isChecked()
    assert tracking.accessibleDescription() == tr("SettingsWindow.behavior_tracking_unavailable")
    for switch in (random, panel._emotion_behavior_switch, panel._move_all_roles_together_switch,
                   panel._birthday_tray_notifications_switch):
        QTest.keyClick(switch.indicator, Qt.Key.Key_Space)
    assert len(changed) == 6
    saved = ConfigManager(tmp_path / "settings.json")
    assert all(saved.get(key) == value for key, value in changed[-1].items())
    assert saved.get("live2d_mutual_gaze_enabled") and not saved.get("live2d_head_tracking_enabled")
    assert saved.get("live2d_idle_actions_enabled") and not saved.get("live2d_random_actions_enabled")


def test_poke_choices_keep_full_names_and_preview_selected_model(panel, monkeypatch, tmp_path):
    motion = "LongMotionName" * 6
    monkeypatch.setattr(panel, "_selected_model_item", lambda: {"character": "arisa", "costume": "test"})
    monkeypatch.setattr(panel._model_manager, "get_motion_names", lambda *_: [motion])
    monkeypatch.setattr(panel._model_manager, "get_expression_names", lambda *_: ["smile"])
    previews = []
    panel._ipc_output = previews.append
    panel._populate_poke_feedback_combos()
    actions, faces = panel._poke_motion_combo, panel._poke_expression_combo
    assert [actions.itemData(i) for i in range(actions.count())] == ["", CLICK_MOTION_RANDOM, CLICK_MOTION_NONE, motion]
    actions.setCurrentIndex(actions.findData(CLICK_MOTION_NONE))
    assert not faces.isEnabled()
    QTest.keyClick(actions, Qt.Key.Key_Down)
    assert faces.isEnabled() and actions.currentText() == actions.toolTip() == motion
    QTest.keyClick(faces, Qt.Key.Key_Down)
    assert previews == [f"PREVIEW_MOTION\tarisa\t{motion}\t", "PREVIEW_MOTION\tarisa\t\tsmile"]
    saved = ConfigManager(tmp_path / "settings.json")
    assert (saved.get("poke_motion"), saved.get("poke_expression")) == (motion, "smile")
