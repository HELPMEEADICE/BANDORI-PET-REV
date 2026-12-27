"""Integrated history paging, disclosure and chart checks with in-memory data."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QDate, QEvent, Qt
from PySide6.QtGui import QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from settings_window.pages.chat_history import ChatHistoryPageMixin
from settings_window.pages.statistics import StatisticsPageMixin
from settings_window.setting_cards import SettingsGroup


class _Panel(ChatHistoryPageMixin, StatisticsPageMixin, QWidget):
    _cfg = None
    _current_char = "first"

    def _make_theme_widget(self, page):
        return page

    def _connect_theme_changed(self, callback):
        pass


@pytest.fixture
def panel(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    window = _Panel()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._model_manager = SimpleNamespace(
        characters=["first", "second"], get_display_name=lambda key: "Same name",
    )
    window._start_history_worker = Mock()
    window._start_history_filter_worker = Mock()
    window._get_stats_db = Mock()
    window.resize(418, 980)
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _open_history(panel):
    QVBoxLayout(panel).addWidget(panel._build_chat_history_page())
    panel.show()
    panel._apply_filter_options({"characters": [], "user_keys": ["first", "second"]})
    QApplication.processEvents()


def test_disclosure_preserves_identity_filters_and_reset_clears_dates(panel):
    _open_history(panel)
    more = panel._history_more_group
    assert not more.toggle.isChecked() and panel._history_dates.isHidden()
    QTest.keyClick(more.toggle, Qt.Key.Key_Space)
    panel._history_character_combo.setCurrentIndex(2)
    panel._history_user_combo.setCurrentIndex(2)
    panel._history_role_combo.setCurrentIndex(1)
    panel._history_source_combo.setCurrentIndex(2)
    panel._history_range_combo.setCurrentIndex(4)
    assert panel._history_dates.isVisible()
    panel._history_start_date.setDate(QDate(2026, 6, 21))
    panel._history_end_date.setDate(QDate(2026, 6, 12))
    panel._history_keyword_edit.setText("note")
    panel._history_search_button.click()
    assert not panel._history_search_timer.isActive()
    QTest.keyClick(more.toggle, Qt.Key.Key_Return)
    assert more.body.isHidden()
    assert panel._history_user_combo.currentText() in more.summary.text()
    assert panel._start_history_worker.call_args.args[0] == {
        "action": "search", "keyword": "note", "date_from": "2026-06-12", "date_to": "2026-06-21",
        "character": "second", "user_key": "second", "role": "user", "source": "group",
        "limit": 50, "offset": 0, "skip_count": True,
    }
    panel._history_reset_button.click()
    assert panel._history_dates.isHidden()
    assert not any(panel._chat_history_query_signature(panel._build_chat_history_query_params()))


def test_paging_does_not_append_the_same_rows_twice(panel):
    _open_history(panel)
    panel._history_refresh_button.click()
    rows = [{"id": n, "character": "first", "content": str(n)} for n in range(62)]
    panel._start_history_worker.call_args.kwargs["on_result"]({"records": rows[:50], "has_more": True})
    panel._load_more_chat_history()
    request = panel._start_history_worker.call_args
    assert request.args[0]["offset"] == 50
    request.kwargs["on_result"]({"records": rows[50:], "has_more": False})
    model = panel._history_qmodel
    assert model.rowCount() == panel._history_data_model.shown_count == 62
    assert [model.index(i, 0).data(Qt.ItemDataRole.UserRole)["id"] for i in range(62)] == list(range(62))


def test_search_highlights_literal_text_without_replacing_whitespace(panel):
    _open_history(panel)
    content = "🎸   <b>Example</b>\nEXAMPLE"
    doc = QTextDocument()
    doc.setPlainText(content)
    panel._history_delegate.set_keyword("example")
    panel._history_delegate._highlight_keyword(doc)
    assert doc.toPlainText() == content
    assert doc.find("Example").charFormat().background().color().name() == "#facc15"


def test_chart_ranges_labels_and_heatmap_hit_testing(panel):
    db = panel._get_stats_db.return_value
    db.get_chat_summary.return_value = {"total_messages": 7, "total_group_messages": 8}
    for name in ("get_usage_today", "get_usage_week", "get_usage_all_time"):
        getattr(db, name).return_value = 3900
    db.get_hourly_heatmap.return_value = [[1] * 24 for _ in range(7)]
    db.get_mood_events_for_chart.return_value = []
    db.get_messages_per_character_range.return_value = [
        {"character": str(i), "count": 100 - i} for i in range(11)
    ]
    db.get_daily_message_counts.return_value = []
    db.get_usage_daily.return_value = [{"day": f"2026-10-{i+1:02}", "seconds": 120} for i in range(30)]
    panel.resize(418, 2048)
    page = panel._build_statistics_page()
    QVBoxLayout(panel).addWidget(page)
    panel.show()
    panel._stats_char_combo.setCurrentIndex(1)
    panel._stats_range_combo.setCurrentIndex(1)
    assert db.get_mood_events_for_chart.call_args.args[:2] == ("second", 30)
    assert db.get_hourly_heatmap.call_args.args[0] == 7
    assert panel._stat_cards["messages"].accessibleDescription() == "15"
    assert panel._affection_chart_view.empty_label.isVisible()
    groups = [g for g in page.findChildren(SettingsGroup) if g.toggle]
    assert len(groups) == 4
    for g in groups:
        assert g.body.isHidden()
        g.setExpanded(True)
    QApplication.processEvents()
    chart = panel._char_messages_chart_view.chart()
    assert len(chart.axes(Qt.Orientation.Vertical)[0].categories()) == 10
    usage = panel._daily_usage_chart_view.chart()
    assert usage.series()[0].barSets()[0].count() == 30
    assert usage.axes(Qt.Orientation.Horizontal)[0].max() == 29.5
    heatmap = panel._heatmap_widget
    for coord in ((0, 0), (3, 11), (6, 23)):
        rect = heatmap._cell_rect(*coord)
        assert heatmap.rect().contains(rect.center().toPoint())
        assert heatmap._cell_at(rect.center()) == coord
