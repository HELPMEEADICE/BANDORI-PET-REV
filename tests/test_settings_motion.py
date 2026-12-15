import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QPointF, QPropertyAnimation
from PySide6.QtGui import QColor, QEnterEvent, QIcon
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QStyleOptionToolButton, QWidget

from bandori_models.model_manager import ModelManager
from settings_window.constants import TitleLabel
from settings_window.motion import fade_in, stagger_in
from settings_window.settings_window import SettingsWindow
from settings_window.widgets import CostumeItem, ModelListItem, NavButton


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(app):
    window = QWidget()
    window.resize(360, 400)
    window.show()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_nav_reverses_in_place_and_caches_both_icon_colors(panel):
    icon = Mock()
    icon.icon.return_value = QIcon()
    button = NavButton("test", icon, "Test", panel)
    button.show()
    animation = button._interaction
    QApplication.sendEvent(button, QEnterEvent(QPointF(), QPointF(), QPointF()))
    animation.setCurrentTime(40)
    assert 0 < animation.levels.x() < 1
    button.setChecked(True)
    animation.setCurrentTime(40)
    halfway = animation.levels
    assert 0 < halfway.y() < 1
    button.setChecked(False)
    assert animation.levels == halfway
    for checked in (False, True, False, True, False):
        button.setChecked(checked)
        animation.setCurrentTime(animation.duration())
        button.grab()
    assert icon.icon.call_count == 2
    button._accent = QColor("#abcdef")
    button.grab()
    assert icon.icon.call_count == 3
    button.setChecked(True)
    panel.hide()
    assert animation.state() == QAbstractAnimation.State.Stopped
    assert animation.levels == QPointF(0, 1)


def test_model_selection_does_not_restyle_per_frame(panel, monkeypatch):
    row = ModelListItem("a", "Test", "Default", False, panel)
    row.show()
    restyle = Mock()
    monkeypatch.setattr(row, "setStyleSheet", restyle)
    row.set_current(True, animate=True)
    animation = row._interaction
    for time in (30, 60, 90, animation.duration()):
        animation.setCurrentTime(time)
        row.grab()
    assert animation.levels.y() == 1
    restyle.assert_not_called()
    panel.showMinimized()
    row.set_current(False, animate=True)
    assert animation.state() == QAbstractAnimation.State.Stopped
    assert animation.levels.y() == 0


def test_stagger_is_bounded_clipped_and_preserves_disabled_effect(panel, app):
    rows = [QWidget(panel) for _ in range(120)]
    for i, row in enumerate(rows):
        row.setGeometry(0, i * 20, 150, 20)
        row.show()
    rows[1].move(0, 500)
    disabled = QGraphicsOpacityEffect(rows[2])
    disabled.setOpacity(0.38)
    rows[2].setGraphicsEffect(disabled)
    stagger_in(rows)
    app.processEvents()
    assert rows[0].graphicsEffect() is not None
    assert rows[1].graphicsEffect() is None
    assert all(row.graphicsEffect() is None for row in rows[9:])
    assert len(panel.findChildren(QPropertyAnimation)) == 7
    rows[0].hide()
    assert rows[0].graphicsEffect() is None
    for anim in panel.findChildren(QPropertyAnimation):
        anim.setCurrentTime(anim.duration())
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not panel.findChildren(QPropertyAnimation)
    assert [row.graphicsEffect() for row in rows if row.graphicsEffect()] == [disabled]
    assert disabled.opacity() == 0.38
    fade_in(rows[0])
    assert rows[0].graphicsEffect() is None


def test_favorite_pulse_only_changes_painted_icon(panel):
    row = CostumeItem("dress", "Dress", panel)
    row.resize(320, 40)
    row.show()
    button = row._favorite_btn
    original = button.geometry()
    option = QStyleOptionToolButton()
    button.click()
    pulse = button._pulse
    pulse.setCurrentTime(70)
    button.initStyleOption(option)
    assert option.iconSize.width() > button.iconSize().width()
    button.click()
    assert button._pulse is pulse
    pulse.setCurrentTime(70)
    button.initStyleOption(option)
    assert option.iconSize.width() < button.iconSize().width()
    assert button.geometry() == original
    panel.hide()
    assert pulse.state() == QAbstractAnimation.State.Stopped
    assert pulse.currentValue() == 0


def test_page_switch_scroll_and_close_during_entrance(app):
    window = SettingsWindow(ModelManager(discover_models=False))
    try:
        window.show()
        app.processEvents()
        window._on_nav_selected("behavior")
        title = window._pages["behavior"].findChild(TitleLabel)
        assert title.graphicsEffect() is not None
        assert window._page_stack.graphicsEffect() is None
        window._on_nav_selected("compact_window")
        assert title.graphicsEffect() is None
        scrollbar = window._sidebar_nav_scroll.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum() // 2)
        assert window._indicator_anim.state() == QAbstractAnimation.State.Stopped
        assert window._nav_indicator.geometry() == window._nav_indicator_geometry("compact_window")
        window.hide()
        assert window.windowOpacity() == 1
        assert window._pages["compact_window"].findChild(TitleLabel).graphicsEffect() is None
    finally:
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
