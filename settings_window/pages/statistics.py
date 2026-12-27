from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtCharts import QBarSet, QChart, QChartView, QDateTimeAxis, QLineSeries
from PySide6.QtCore import QDateTime, QLocale, QMargins, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QCursor, QFont, QBrush
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget
from datetime import datetime

from qfluentwidgets import IconWidget

from settings_window.constants import FluentIcon, PushButton, _tr, current_language, isDarkTheme, user_key_from_config
from settings_window.setting_cards import SettingsGroup, SettingsNameComboBox, page_layout, setting_hint
from settings_window.widgets import PageRefreshTimer, connect_theme_changed_weak


_AFFECTION_COLOR = QColor("#e4004f")
_TRUST_COLOR = QColor("#10b981")
_FAMILIARITY_COLOR = QColor("#f59e0b")
_MSG_TREND_COLOR = QColor("#3b82f6")
_USAGE_BAR_COLOR = QColor("#8b5cf6")
_HEATMAP_LIGHT = ["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"]
_HEATMAP_DARK = ["#2d2d2d", "#0d4429", "#1a7a3a", "#30a14e", "#39d353"]
_HEATMAP_GAP = 2
_HEATMAP_ROWS = 7
_HEATMAP_COLS = 24


def _format_duration(seconds: int) -> str:
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return _tr("StatisticsPage.duration_hm", default="{h}小时{m}分钟", h=hours, m=minutes)
    return _tr("StatisticsPage.duration_m", default="{m}分钟", m=minutes)


def _truncate_name(name: str, max_len: int = 6) -> str:
    return name[:max_len] + "…" if len(name) > max_len else name


def _parse_chart_datetime(value: str) -> datetime:
    text = str(value or "").strip()
    for fmt, length in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(text[:length], fmt)
        except ValueError:
            continue
    return datetime.now()


def _chart_x(value: str) -> int:
    return int(_parse_chart_datetime(value).timestamp() * 1000)


def _chart_time_label(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 16:
        return text[5:16]
    if len(text) >= 10:
        return text[5:10]
    return text


def _make_datetime_axis(values: list[str]) -> QDateTimeAxis:
    from PySide6.QtCharts import QDateTimeAxis

    axis_x = QDateTimeAxis()
    points = [_chart_x(value) for value in values]
    if points:
        min_x = min(points)
        max_x = max(points)
        if min_x == max_x:
            max_x = min_x + 86_400_000
        axis_x.setRange(QDateTime.fromMSecsSinceEpoch(min_x), QDateTime.fromMSecsSinceEpoch(max_x))
        span_days = max(1, int((max_x - min_x) / 86_400_000))
        axis_x.setFormat("MM-dd" if span_days > 2 else "MM-dd HH:mm")
    axis_x.setTickCount(min(6, max(2, len({value[:10] for value in values if value}))))
    axis_x.setLabelsAngle(-35)
    return axis_x


def _make_empty_chart(hint: str) -> QChart:
    from PySide6.QtCharts import QChart

    chart = QChart()
    chart.setProperty("emptyHint", hint)
    return chart


def _replace_chart(view: QChartView, chart: QChart):
    # QChartView releases ownership of the old chart without deleting it.
    previous = view.chart()
    view.setChart(chart)
    hint = chart.property("emptyHint")
    view.empty_label.setText(hint or "")
    view.empty_label.setVisible(bool(hint))
    view.setVisible(not hint)
    if previous is not None and previous is not chart:
        previous.deleteLater()


def _connect_line_tooltip(series: QLineSeries, labels: list[str], suffix: str = ""):
    name = series.name()
    def _on_hovered(point: QPointF, state: bool):
        if not state:
            QToolTip.hideText()
            return
        if isinstance(labels, dict):
            label = labels.get(int(round(point.x())), "")
        else:
            idx = int(point.x())
            label = labels[idx] if 0 <= idx < len(labels) else ""
        val = int(point.y())
        text = f"{label}\n{name}: {val}{suffix}" if label else f"{name}: {val}{suffix}"
        QToolTip.showText(QCursor.pos(), text)
    series.hovered.connect(_on_hovered)


def _connect_bar_tooltip(bar_set: QBarSet, labels: list[str], *, minutes=False):
    name = bar_set.label()
    def _on_hovered(state: bool, index: int):
        if not state:
            QToolTip.hideText()
            return
        if 0 <= index < len(labels):
            label = labels[index]
        else:
            label = ""
        val = int(bar_set.at(index))
        display = _tr("StatisticsPage.duration_minutes", m=val) if minutes else f"{name}  {val}"
        text = f"{label}\n{display}" if label else display
        QToolTip.showText(QCursor.pos(), text)
    bar_set.hovered.connect(_on_hovered)


def _heatmap_level(value: int, thresholds: list[int]) -> int:
    if value <= 0:
        return 0
    for i, t in enumerate(thresholds, start=1):
        if value <= t:
            return i
    return len(thresholds)


class _HeatmapWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._data: list[list[int]] = []
        self._thresholds: list[int] = [0, 0, 0, 0]
        self._colors: list[str] = list(_HEATMAP_LIGHT)
        self._hover_row = -1
        self._hover_col = -1
        self._label_font = QFont()
        self._label_font.setPixelSize(12)
        locale = QLocale(current_language())
        self._days = [locale.standaloneDayName(d, QLocale.FormatType.ShortFormat) for d in range(1, 8)]
        self._label_width = max(36, max(self.fontMetrics().horizontalAdvance(d) for d in self._days) + 6)
        self._empty_hint = ""
        self.setMouseTracking(True)
        self._update_theme()
        connect_theme_changed_weak(self, "_update_theme")
        connect_theme_changed_weak(self, "update")

    def set_data(self, grid: list[list[int]], empty_hint: str = ""):
        self._data = grid
        self._hover_row = self._hover_col = -1
        self._empty_hint = empty_hint
        all_vals = [v for row in grid for v in row if v > 0]
        if all_vals:
            all_vals.sort()
            n = len(all_vals)
            self._thresholds = [
                all_vals[n // 5],
                all_vals[n * 2 // 5],
                all_vals[n * 3 // 5],
                all_vals[n * 4 // 5],
            ]
        else:
            self._thresholds = [0, 0, 0, 0]
        self.update()

    def _update_theme(self):
        self._colors = list(_HEATMAP_DARK if isDarkTheme() else _HEATMAP_LIGHT)

    def minimumSizeHint(self):
        return QSize(260, 134)

    def sizeHint(self):
        return QSize(470, 140)

    def _cell_rect(self, row: int, col: int) -> QRectF:
        step_x = (self.width() - self._label_width) / _HEATMAP_COLS
        step_y = (self.height() - 22) / _HEATMAP_ROWS
        return QRectF(self._label_width + col * step_x, 22 + row * step_y,
                      step_x - _HEATMAP_GAP, step_y - _HEATMAP_GAP)

    def _cell_at(self, pos) -> tuple[int, int]:
        cell = self._cell_rect(0, 0)
        col = int((pos.x() - cell.x()) // (cell.width() + _HEATMAP_GAP))
        row = int((pos.y() - cell.y()) // (cell.height() + _HEATMAP_GAP))
        if 0 <= row < _HEATMAP_ROWS and 0 <= col < _HEATMAP_COLS and self._cell_rect(row, col).contains(pos):
            return row, col
        return -1, -1

    def mouseMoveEvent(self, event):
        row, col = self._cell_at(event.position())
        if row != self._hover_row or col != self._hover_col:
            self._hover_row = row
            self._hover_col = col
            self.update()
        if 0 <= row < _HEATMAP_ROWS and 0 <= col < _HEATMAP_COLS and self._data:
            val = self._data[row][col]
            day = self._days[row]
            hour_str = f"{col:02d}:00-{col:02d}:59"
            msg_text = _tr("SettingsWindow.statistics_heatmap_msgs", default="{count} 条消息", count=val)
            text = f"{day} {hour_str}\n{msg_text}"
            QToolTip.showText(QCursor.pos(), text, self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, event):
        self._hover_row = -1
        self._hover_col = -1
        self.update()
        QToolTip.hideText()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(self._label_font)

        dark = isDarkTheme()
        text_color = QColor("#c0c0c0" if dark else "#555555")
        painter.setPen(text_color)

        has_data = any(v > 0 for row in self._data for v in row) if self._data else False

        for r, label in enumerate(self._days):
            cell = self._cell_rect(r, 0)
            painter.drawText(QRectF(0, cell.y() - 2, self._label_width - 6, cell.height() + 4),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)
        for c in range(0, _HEATMAP_COLS, 3):
            cell = self._cell_rect(0, c)
            painter.drawText(QRectF(cell.x(), 0, cell.width() * 2, 19),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, f"{c:02d}")
        if not has_data:
            area = self._cell_rect(0, 0).united(self._cell_rect(_HEATMAP_ROWS - 1, _HEATMAP_COLS - 1))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(self._colors[0])))
            painter.drawRoundedRect(area, 4, 4)
            painter.setPen(text_color)
            hint = self._empty_hint or _tr("SettingsWindow.statistics_no_heatmap")
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, hint)
            painter.end()
            return

        pen = QPen()
        pen.setWidth(1)
        for r in range(_HEATMAP_ROWS):
            for c in range(_HEATMAP_COLS):
                val = self._data[r][c] if r < len(self._data) and c < len(self._data[r]) else 0
                level = _heatmap_level(val, self._thresholds)
                color = QColor(self._colors[level])
                rect = self._cell_rect(r, c)
                if r == self._hover_row and c == self._hover_col:
                    pen.setColor(QColor("#ffffff" if dark else "#333333"))
                    painter.setPen(pen)
                    painter.setBrush(QBrush(color))
                    painter.drawRoundedRect(rect, 2, 2)
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(color))
                    painter.drawRoundedRect(rect, 2, 2)
        painter.end()


class _StatCard(QFrame):
    def __init__(self, title, icon, color, parent):
        super().__init__(parent)
        self.setObjectName("statCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._accent = QColor(color)
        self._symbol = icon
        column = QVBoxLayout(self)
        column.setContentsMargins(14, 10, 14, 10)
        column.setSpacing(4)
        header = QHBoxLayout()
        self._icon = IconWidget(self)
        self._icon.setFixedSize(17, 17)
        header.addWidget(self._icon)
        header.addWidget(setting_hint(title, self), 1)
        column.addLayout(header)
        self._value_label = QLabel("—", self)
        self._value_label.setTextFormat(Qt.TextFormat.PlainText)
        self._value_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._value_label.setFixedHeight(30)
        column.addWidget(self._value_label)
        self.setAccessibleName(title)
        self._apply_theme()
        connect_theme_changed_weak(self, "_apply_theme")

    def set_value(self, value: str):
        self._value_label.setText(value)
        self.setAccessibleDescription(value)
        self._fit_value()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_value()

    def _fit_value(self):
        label = self._value_label
        for size in (22, 19, 16, 14, 12):
            font = label.font()
            font.setPixelSize(size)
            font.setWeight(QFont.Weight.DemiBold)
            label.setFont(font)
            if label.fontMetrics().horizontalAdvance(label.text()) <= label.width():
                break
        label.setToolTip(label.text())

    def _apply_theme(self):
        dark = isDarkTheme()
        self._icon.setIcon(self._symbol.icon(color=self._accent.lighter(135) if dark else self._accent.darker(120)))
        self.setStyleSheet(f"""
            QFrame#statCard {{
                background: {'rgba(255,255,255,11)' if dark else 'rgba(0,0,0,6)'};
                border: 1px solid {'rgba(255,255,255,22)' if dark else 'rgba(0,0,0,27)'};
                border-radius: 9px;
            }}
            QFrame#statCard > QLabel {{ color: {'#f3f3f3' if dark else '#1b1b1b'}; }}
        """)


class StatisticsPageMixin:
    def _build_statistics_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("statisticsPage")
        refresh = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.memory_refresh"), page)
        refresh.setFixedHeight(36)
        refresh.clicked.connect(self._refresh_statistics)
        layout = page_layout(
            page, _tr("SettingsWindow.statistics_title"), _tr("SettingsWindow.statistics_subtitle"),
            accent="#8b5cf6", name="Statistics", header_action=refresh,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        cards = QGridLayout()
        cards.setSpacing(8)
        self._stat_cards = {}
        for index, (key, title, icon, color) in enumerate((
            ("messages", "total_messages", FluentIcon.CHAT, _TRUST_COLOR),
            ("usage_today", "usage_today", FluentIcon.STOP_WATCH, _FAMILIARITY_COLOR),
            ("usage_week", "usage_week", FluentIcon.CALENDAR, _MSG_TREND_COLOR),
            ("usage_total", "usage_total", FluentIcon.HISTORY, _USAGE_BAR_COLOR),
        )):
            card = _StatCard(_tr("SettingsWindow.statistics_" + title), icon, color, page)
            cards.addWidget(card, index // 2, index % 2)
            self._stat_cards[key] = card
        cards.setColumnStretch(0, 1)
        cards.setColumnStretch(1, 1)
        layout.addLayout(cards)

        controls = QHBoxLayout()
        controls.setSpacing(12)
        self._stats_char_combo = SettingsNameComboBox(page)
        self._stats_range_combo = SettingsNameComboBox(page)
        for key, combo in (("select_character", self._stats_char_combo), ("time_range", self._stats_range_combo)):
            title = _tr("SettingsWindow.statistics_" + key)
            combo.setAccessibleName(title)
            field = QVBoxLayout()
            field.setSpacing(5)
            field.addWidget(setting_hint(title, page))
            field.addWidget(combo)
            controls.addLayout(field, 1)
        for period, days in (("7d", 7), ("30d", 30), ("all", 0)):
            self._stats_range_combo.add_choice(_tr("SettingsWindow.statistics_time_range_" + period), days)
        self._stats_range_combo.currentIndexChanged.connect(self._refresh_statistics)
        layout.addLayout(controls)

        self._affection_chart_view = self._stats_chart(
            layout, "affection_trend", FluentIcon.HEART, 257, collapsible=False,
        )
        self._char_messages_chart_view = self._stats_chart(
            layout, "chat_per_character", FluentIcon.PIE_SINGLE, 252,
        )
        heatmap = self._stats_heatmap = SettingsGroup(
            layout, _tr("SettingsWindow.statistics_heatmap_title"), FluentIcon.DATE_TIME, collapsible=True,
        )
        self._heatmap_widget = _HeatmapWidget(heatmap.body)
        self._heatmap_widget.setAccessibleName(heatmap.accessibleName())
        heatmap.body_layout.addWidget(self._heatmap_widget)
        self._daily_msg_chart_view = self._stats_chart(layout, "daily_messages", FluentIcon.MESSAGE, 220)
        self._daily_usage_chart_view = self._stats_chart(layout, "daily_usage", FluentIcon.STOP_WATCH, 220)

        self._stats_db = None
        self._stats_refresh_timer = PageRefreshTimer(page, 60_000, self._refresh_statistics)
        self._refresh_chart_themes()
        self._connect_theme_changed(self._refresh_chart_themes)
        self._populate_character_combo()
        return page

    @staticmethod
    def _stats_chart(layout, key, icon, height, collapsible=True):
        from PySide6.QtCharts import QChartView

        group = SettingsGroup(layout, _tr("SettingsWindow.statistics_" + key), icon, collapsible=collapsible)
        view = QChartView(group.body)
        view.group = group
        view.setAccessibleName(group.accessibleName())
        view.setRenderHint(QPainter.RenderHint.Antialiasing)
        view.setFixedHeight(height)
        view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        view.empty_label = setting_hint("", group.body)
        view.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        view.empty_label.hide()
        group.body_layout.addWidget(view)
        group.body_layout.addWidget(view.empty_label)
        return view

    def _populate_character_combo(self):
        self._stats_char_combo.blockSignals(True)
        self._stats_char_combo.clear()
        chars = self._model_manager.characters if hasattr(self, "_model_manager") else []
        for char_key in chars:
            name = self._model_manager.get_display_name(char_key) if hasattr(self, "_model_manager") else char_key
            self._stats_char_combo.add_choice(name, char_key)
        if self._current_char and self._current_char in chars:
            idx = self._stats_char_combo.findData(self._current_char)
            if idx >= 0:
                self._stats_char_combo.setCurrentIndex(idx)
        elif self._stats_char_combo.count() > 0:
            self._stats_char_combo.setCurrentIndex(0)
        self._stats_char_combo.blockSignals(False)
        self._stats_char_combo.currentIndexChanged.connect(self._refresh_statistics)

    def _get_stats_db(self):
        if self._stats_db is None:
            from bandori_core.database_manager import DatabaseManager
            self._stats_db = DatabaseManager()
        return self._stats_db

    def _refresh_statistics(self, *_args):
        days = self._stats_range_combo.itemData(self._stats_range_combo.currentIndex()) or 0
        char_key = self._stats_char_combo.itemData(self._stats_char_combo.currentIndex()) or ""
        user_key = user_key_from_config(self._cfg) if hasattr(self, "_cfg") else ""
        db = self._get_stats_db()
        self._refresh_overview_cards(db)
        self._refresh_affection_chart(db, char_key, days, user_key)
        self._refresh_heatmap(db, user_key)
        self._refresh_char_messages_chart(db, days, user_key)
        self._refresh_daily_msg_chart(db, days, user_key)
        self._refresh_daily_usage_chart(db, days)

    def _refresh_overview_cards(self, db):
        summary = db.get_chat_summary()
        total_msgs = summary["total_messages"] + summary["total_group_messages"]
        self._stat_cards["messages"].set_value(str(total_msgs))
        self._stat_cards["usage_today"].set_value(_format_duration(db.get_usage_today()))
        self._stat_cards["usage_week"].set_value(_format_duration(db.get_usage_week()))
        self._stat_cards["usage_total"].set_value(_format_duration(db.get_usage_all_time()))

    def _refresh_affection_chart(self, db, character: str, days: int, user_key: str = ""):
        from PySide6.QtCharts import QChart, QLineSeries, QValueAxis

        no_char_hint = _tr("SettingsWindow.statistics_select_char_hint", default="请在下方选择角色")
        no_data_hint = _tr("SettingsWindow.statistics_no_affection_data", default="暂无好感度变化记录")

        if not character:
            chart = _make_empty_chart(no_char_hint)
            self._apply_chart_theme(chart)
            _replace_chart(self._affection_chart_view, chart)
            return
        events = db.get_mood_events_for_chart(character, days, user_key)
        if not events:
            chart = _make_empty_chart(no_data_hint)
            self._apply_chart_theme(chart)
            _replace_chart(self._affection_chart_view, chart)
            return

        affection_series = QLineSeries()
        affection_series.setName(_tr("SettingsWindow.statistics_affection", default="好感度"))
        trust_series = QLineSeries()
        trust_series.setName(_tr("SettingsWindow.statistics_trust", default="信任"))
        familiarity_series = QLineSeries()
        familiarity_series.setName(_tr("SettingsWindow.statistics_familiarity", default="熟悉度"))

        min_val, max_val = 100, 0
        point_labels = {}
        for i, ev in enumerate(events):
            x = _chart_x(ev["day"])
            point_labels[x] = _chart_time_label(ev["day"])
            affection_series.append(x, ev["affection"])
            trust_series.append(x, ev["trust"])
            familiarity_series.append(x, ev["familiarity"])
            min_val = min(min_val, ev["affection"], ev["trust"], ev["familiarity"])
            max_val = max(max_val, ev["affection"], ev["trust"], ev["familiarity"])

        chart = QChart()
        chart.addSeries(affection_series)
        chart.addSeries(trust_series)
        chart.addSeries(familiarity_series)
        chart.setAnimationOptions(QChart.AnimationOptions.SeriesAnimations)
        chart.setAnimationDuration(175)

        axis_x = _make_datetime_axis([ev["day"] for ev in events])
        chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
        affection_series.attachAxis(axis_x)
        trust_series.attachAxis(axis_x)
        familiarity_series.attachAxis(axis_x)

        axis_y = QValueAxis()
        lo = max(0, min_val - 5)
        hi = min(100, max_val + 5)
        if lo >= hi:
            hi = lo + 10
        axis_y.setRange(lo, hi)
        axis_y.setLabelFormat("%d")
        chart.addAxis(axis_y, Qt.AlignmentFlag.AlignLeft)
        affection_series.attachAxis(axis_y)
        trust_series.attachAxis(axis_y)
        familiarity_series.attachAxis(axis_y)

        if len(events) == 1:
            for line in (affection_series, trust_series, familiarity_series):
                line.setPointsVisible(True)
        affection_series.setPen(QPen(_AFFECTION_COLOR, 2))
        trust_series.setPen(QPen(_TRUST_COLOR, 2))
        familiarity_series.setPen(QPen(_FAMILIARITY_COLOR, 2))

        _connect_line_tooltip(affection_series, point_labels)
        _connect_line_tooltip(trust_series, point_labels)
        _connect_line_tooltip(familiarity_series, point_labels)

        chart.legend().setVisible(True)
        chart.legend().setAlignment(Qt.AlignmentFlag.AlignBottom)
        self._apply_chart_theme(chart)
        _replace_chart(self._affection_chart_view, chart)

    def _refresh_heatmap(self, db, user_key: str = ""):
        grid = db.get_hourly_heatmap(7, user_key)
        self._heatmap_widget.set_data(grid)
        self._stats_heatmap.setSummary(_tr("SettingsWindow.statistics_time_range_7d") + "  ·  " +
                                       _tr("SettingsWindow.statistics_heatmap_msgs", count=sum(map(sum, grid))))

    def _refresh_char_messages_chart(self, db, days: int, user_key: str = ""):
        from PySide6.QtCharts import QBarCategoryAxis, QBarSet, QChart, QHorizontalBarSeries, QValueAxis

        self._char_messages_chart_view.group.setSummary(
            self._stats_range_combo.currentText() + "  ·  " + _tr("SettingsWindow.statistics_top")
        )
        no_data_hint = _tr("SettingsWindow.statistics_no_messages", default="暂无对话记录")

        per_char = db.get_messages_per_character_range(days, user_key)
        if not per_char:
            chart = _make_empty_chart(no_data_hint)
            self._apply_chart_theme(chart)
            _replace_chart(self._char_messages_chart_view, chart)
            return

        # QHorizontalBarSeries lists the first item at the bottom.
        top = per_char[:10][::-1]
        names = [item["character"] for item in top]
        counts = [item["count"] for item in top]
        display_names = []
        full_names = []
        for c in names:
            if hasattr(self, "_model_manager"):
                full_name = self._model_manager.get_display_name(c) or c
            else:
                full_name = c
            full_names.append(full_name)
            short = _truncate_name(full_name)
            label = short
            number = 1
            while label in display_names:
                number += 1
                label = f"{short} ({number})"
            display_names.append(label)

        bar_set = QBarSet(_tr("SettingsWindow.statistics_messages", default="消息数"))
        for c in counts:
            bar_set.append(c)
        bar_set.setColor(_MSG_TREND_COLOR)
        bar_set.setBorderColor(Qt.GlobalColor.transparent)

        series = QHorizontalBarSeries()
        series.append(bar_set)

        chart = QChart()
        chart.addSeries(series)
        chart.setAnimationOptions(QChart.AnimationOptions.SeriesAnimations)
        chart.setAnimationDuration(175)

        # Horizontal bars leave room for all ten labels, even on narrow panes.
        categories = QBarCategoryAxis()
        categories.append(display_names)
        categories.setTruncateLabels(False)
        categories.setGridLineVisible(False)
        chart.addAxis(categories, Qt.AlignmentFlag.AlignLeft)
        series.attachAxis(categories)

        amounts = QValueAxis()
        amounts.setLabelFormat("%d")
        amounts.setRange(0, max(4, max(counts)))
        chart.addAxis(amounts, Qt.AlignmentFlag.AlignBottom)
        series.attachAxis(amounts)

        chart.legend().setVisible(False)
        _connect_bar_tooltip(bar_set, full_names)

        self._apply_chart_theme(chart)
        _replace_chart(self._char_messages_chart_view, chart)

    def _refresh_daily_msg_chart(self, db, days: int, user_key: str = ""):
        from PySide6.QtCharts import QChart, QLineSeries, QValueAxis

        no_data_hint = _tr("SettingsWindow.statistics_no_messages", default="暂无对话记录")

        actual_days = days if days > 0 else 30
        daily = db.get_daily_message_counts(actual_days, user_key)
        self._daily_msg_chart_view.group.setSummary(
            _tr("SettingsWindow.statistics_days", count=actual_days) + "  ·  " +
            _tr("SettingsWindow.statistics_heatmap_msgs", count=sum(item["count"] for item in daily))
        )
        if not daily:
            chart = _make_empty_chart(no_data_hint)
            self._apply_chart_theme(chart)
            _replace_chart(self._daily_msg_chart_view, chart)
            return

        series = QLineSeries()
        series.setName(_tr("SettingsWindow.statistics_messages", default="消息数"))
        max_val = 0
        point_labels = {}
        for d in daily:
            x = _chart_x(d["day"])
            point_labels[x] = _chart_time_label(d["day"])
            series.append(x, d["count"])
            max_val = max(max_val, d["count"])

        chart = QChart()
        chart.addSeries(series)
        chart.setAnimationOptions(QChart.AnimationOptions.SeriesAnimations)
        chart.setAnimationDuration(175)

        axis_x = _make_datetime_axis([d["day"] for d in daily])
        chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
        series.attachAxis(axis_x)

        axis_y = QValueAxis()
        axis_y.setRange(0, max(max_val + 2, 10))
        axis_y.setLabelFormat("%d")
        chart.addAxis(axis_y, Qt.AlignmentFlag.AlignLeft)
        series.attachAxis(axis_y)

        series.setPointsVisible(len(daily) == 1)
        series.setPen(QPen(_MSG_TREND_COLOR, 2))
        _connect_line_tooltip(series, point_labels)

        chart.legend().setVisible(False)
        self._apply_chart_theme(chart)
        _replace_chart(self._daily_msg_chart_view, chart)

    def _refresh_daily_usage_chart(self, db, days: int):
        from PySide6.QtCharts import QCategoryAxis, QBarSeries, QBarSet, QChart, QValueAxis

        no_data_hint = _tr("SettingsWindow.statistics_no_usage", default="暂无使用记录")

        actual_days = days if days > 0 else 14
        daily = db.get_usage_daily(actual_days)
        self._daily_usage_chart_view.group.setSummary(
            _tr("SettingsWindow.statistics_days", count=actual_days) + "  ·  " +
            _format_duration(sum(item["seconds"] for item in daily))
        )
        if not daily:
            chart = _make_empty_chart(no_data_hint)
            self._apply_chart_theme(chart)
            _replace_chart(self._daily_usage_chart_view, chart)
            return

        bar_set = QBarSet(_tr("SettingsWindow.statistics_daily_usage"))
        max_val = 0
        date_labels = []
        for d in daily:
            minutes = d["seconds"] // 60
            bar_set.append(minutes)
            max_val = max(max_val, minutes)
            date_labels.append(d["day"][5:] if len(d["day"]) > 5 else d["day"])
        bar_set.setColor(_USAGE_BAR_COLOR)
        bar_set.setBorderColor(Qt.GlobalColor.transparent)

        series = QBarSeries()
        series.append(bar_set)

        chart = QChart()
        chart.addSeries(series)
        chart.setAnimationOptions(QChart.AnimationOptions.SeriesAnimations)
        chart.setAnimationDuration(175)

        # Repeating blank categories drops bars in QBarCategoryAxis. Keep
        # every integer x position and label a handful of dates.
        axis_x = QCategoryAxis()
        axis_x.setStartValue(-0.5)
        axis_x.setRange(-0.5, len(date_labels) - 0.5)
        axis_x.setLabelsPosition(QCategoryAxis.AxisLabelsPosition.AxisLabelsPositionOnValue)
        for i in sorted({round((len(date_labels) - 1) * j / 5) for j in range(6)}):
            axis_x.append(date_labels[i], i)
        axis_x.setLabelsAngle(-35)
        chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
        series.attachAxis(axis_x)

        axis_y = QValueAxis()
        axis_y.setRange(0, max(max_val + 2, 10))
        axis_y.setLabelFormat("%d")
        chart.addAxis(axis_y, Qt.AlignmentFlag.AlignLeft)
        series.attachAxis(axis_y)

        _connect_bar_tooltip(bar_set, date_labels, minutes=True)

        chart.legend().setVisible(False)
        self._apply_chart_theme(chart)
        _replace_chart(self._daily_usage_chart_view, chart)

    def _apply_chart_theme(self, chart: QChart):
        from PySide6.QtCharts import QValueAxis

        dark = isDarkTheme()
        ink = QColor("#d0d4da" if dark else "#49515f")
        chart.setBackgroundVisible(False)
        chart.setMargins(QMargins(0, 0, 0, 0))
        chart.legend().setLabelColor(ink)
        for axis in chart.axes():
            axis.setLabelsColor(ink)
            axis.setGridLineColor(QColor("#424242" if dark else "#e1e3e6"))
            axis.setLineVisible(False)
            if isinstance(axis, QValueAxis):
                axis.setMinorGridLineVisible(False)

    @staticmethod
    def _apply_chart_view_theme(view: QChartView):
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setBackgroundBrush(QBrush(Qt.GlobalColor.transparent))
        view.viewport().setAutoFillBackground(False)
        view.setStyleSheet("background: transparent; border: none;")

    def _refresh_chart_themes(self):
        for view in (
            self._affection_chart_view,
            self._char_messages_chart_view,
            self._daily_msg_chart_view,
            self._daily_usage_chart_view,
        ):
            self._apply_chart_view_theme(view)
            chart = view.chart()
            if chart:
                self._apply_chart_theme(chart)
