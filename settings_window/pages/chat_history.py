import re
import threading

from PySide6.QtCore import QDate, QModelIndex, QRect, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QShortcut, QTextCharFormat, QTextDocument
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QListView,
    QSizePolicy,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import DatePicker, ListView, ProgressRing
from qfluentwidgets.components.date_time.picker_base import PickerColumnFormatter

from bandori_core.i18n_manager import date_picker_months
from settings_window.constants import (
    DatabaseManager, FluentIcon, LineEdit, PrimaryPushButton, PushButton, StrongBodyLabel,
    _tr, display_user_name, isDarkTheme,
)
from settings_window.setting_cards import AdaptiveRow, SettingsGroup, SettingsNameComboBox, _label_control, page_layout, setting_hint
from bandori_services.network_worker import delete_thread_when_stopped


class _I18nMonthFormatter(PickerColumnFormatter):
    def __init__(self):
        super().__init__()
        self.months = date_picker_months()

    def encode(self, month):
        return self.months[int(month) - 1]

    def decode(self, value):
        return self.months.index(value) + 1


class _ChatHistoryWorker(QThread):
    finished = Signal(object)
    error = Signal(str)
    completed = Signal()

    def __init__(self, db_factory, query_params: dict, parent=None):
        super().__init__(parent)
        self._db_factory = db_factory
        self._query_params = dict(query_params)
        self._db_lock = threading.Lock()
        self._db = None

    def requestInterruption(self):
        with self._db_lock:
            db = self._db
        connection = getattr(db, "_conn", None)
        if connection is not None:
            try:
                connection.interrupt()
            except Exception:
                pass
        super().requestInterruption()

    def run(self):
        try:
            db = self._db_factory()
            with self._db_lock:
                self._db = db
            if self.isInterruptionRequested():
                return
            params = dict(self._query_params)
            action = params.pop("action", "search")
            if action == "filters":
                result = db.get_chat_history_filter_options()
            else:
                result = db.search_chat_history(**params)
            if not self.isInterruptionRequested():
                self.finished.emit(result)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.error.emit(str(exc))
        finally:
            with self._db_lock:
                db = self._db
                self._db = None
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
            self.completed.emit()


class ChatHistoryModel:
    """聊天记录数据模型，管理记录列表和分页状态"""

    def __init__(self):
        self.records: list[dict] = []
        self.total: int = 0
        self.has_more: bool = False
        self.keyword: str = ""

    def clear(self):
        self.records.clear()
        self.total = 0
        self.has_more = False

    def append_records(self, records: list[dict]):
        self.records.extend(records)

    def set_result(self, result: dict):
        self.total = result.get("total", -1)
        self.has_more = result.get("has_more", False)

    @property
    def shown_count(self) -> int:
        return len(self.records)


class ChatHistoryDelegate(QStyledItemDelegate):
    """聊天记录渲染代理，使用 QPainter 绘制卡片"""

    _CARD_RADIUS = 10
    _CARD_PADDING_H = 14
    _CARD_PADDING_V = 11
    _CARD_SPACING = 7
    _CARD_MARGIN_BOTTOM = 9

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hoverRow = -1
        self.pressedRow = -1
        self.selectedRows = set()
        self._keyword = ""
        self._colors = {
            "card_bg": "#ffffff",
            "border": "#e3e7ee",
            "muted": "#687385",
            "text": "#20242a",
            "highlight_bg": "#facc15",
            "highlight_fg": "#111827",
        }

    def setHoverRow(self, row: int):
        self.hoverRow = row

    def setPressedRow(self, row: int):
        self.pressedRow = row

    def setSelectedRows(self, indexes):
        self.selectedRows.clear()
        for index in indexes:
            self.selectedRows.add(index.row())
            if index.row() == self.pressedRow:
                self.pressedRow = -1

    def set_keyword(self, keyword: str):
        self._keyword = keyword

    def update_theme(self, dark: bool):
        if dark:
            self._colors = {
                "card_bg": "#242424",
                "border": "#3b3b3b",
                "muted": "#a7b0bf",
                "text": "#f2f2f2",
                "highlight_bg": "#facc15",
                "highlight_fg": "#111827",
            }
        else:
            self._colors = {
                "card_bg": "#ffffff",
                "border": "#e3e7ee",
                "muted": "#687385",
                "text": "#20242a",
                "highlight_bg": "#facc15",
                "highlight_fg": "#111827",
            }

    def _parts(self, record, width):
        # Use the same layout for measurement and painting, including long URLs
        # and multi-line messages. Plain text also keeps user markup literal.
        for text, size, bold, key in (
            (self._build_header_text(record), 14, True, "text"),
            (self._build_meta_text(record), 13, False, "muted"),
            (str(record.get("content") or ""), 14, False, "text"),
        ):
            doc = QTextDocument()
            font = QFont()
            font.setPixelSize(size)
            font.setBold(bold)
            doc.setDefaultFont(font)
            doc.setDocumentMargin(0)
            doc.setTextWidth(max(1, width))
            doc.setPlainText(text)
            yield doc, key

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex):
        record = index.data(Qt.ItemDataRole.UserRole)
        if not record:
            return
        rect = option.rect.adjusted(0, 0, -1, -self._CARD_MARGIN_BOTTOM)
        painter.save()
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor(self._colors["border"]))
        painter.setBrush(QColor(self._colors["card_bg"]))
        painter.drawRoundedRect(rect, self._CARD_RADIUS, self._CARD_RADIUS)
        painter.translate(rect.left() + self._CARD_PADDING_H, rect.top() + self._CARD_PADDING_V)
        for part, (doc, key) in enumerate(self._parts(record, rect.width() - 2 * self._CARD_PADDING_H)):
            if part == 2 and self._keyword:
                self._highlight_keyword(doc)
            context = doc.documentLayout().PaintContext()
            context.palette.setColor(context.palette.ColorRole.Text, QColor(self._colors[key]))
            doc.documentLayout().draw(painter, context)
            painter.translate(0, doc.size().height() + self._CARD_SPACING)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        record = index.data(Qt.ItemDataRole.UserRole)
        if not record:
            return QSize()
        width = option.rect.width() - 1 - 2 * self._CARD_PADDING_H
        height = sum(doc.size().height() for doc, _ in self._parts(record, width))
        height += 2 * (self._CARD_PADDING_V + self._CARD_SPACING) + self._CARD_MARGIN_BOTTOM
        return QSize(option.rect.width(), max(80, round(height)))

    def _highlight_keyword(self, doc):
        style = QTextCharFormat()
        style.setBackground(QColor(self._colors["highlight_bg"]))
        style.setForeground(QColor(self._colors["highlight_fg"]))
        cursor = doc.find(self._keyword)
        while not cursor.isNull():
            cursor.mergeCharFormat(style)
            cursor = doc.find(self._keyword, cursor)

    def _build_header_text(self, record: dict) -> str:
        source = _tr(
            "SettingsWindow.chat_history_group", default="群聊"
        ) if record.get("source") == "group" else _tr(
            "SettingsWindow.chat_history_private", default="私聊"
        )
        character = record.get("_display_character", "")
        speaker = record.get("_display_speaker", "")
        if character == speaker and speaker:
            return f"{speaker} · {source}"
        return _tr(
            "SettingsWindow.chat_history_record_header",
            default="{speaker} · {source} · {character}",
            speaker=speaker, source=source, character=character,
        )

    def _build_meta_text(self, record: dict) -> str:
        user = record.get("_display_user", "")
        time = record.get("created_at", "")
        return _tr(
            "SettingsWindow.chat_history_record_meta",
            default="{time} · 用户身份：{user}",
            time=time, user=user,
        )


class ChatHistoryListView(ListView):
    """继承 qfluentwidgets.ListView，使用 Fluent 风格滚动条"""

    load_more_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._has_more = False

        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QListView.SelectionMode.NoSelection)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setResizeMode(QListView.ResizeMode.Adjust)

        # 连接滚动信号
        self.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)

    def set_has_more(self, has_more: bool):
        self._has_more = has_more

    def sizeHint(self):
        return QSize(320, 236)

    def _on_scroll_changed(self, value: int):
        if not self._has_more:
            return
        scrollbar = self.verticalScrollBar()
        if scrollbar.maximum() - value < 100:
            self.load_more_requested.emit()


def _filter_field(container, parent, key, control):
    title = _tr("SettingsWindow.chat_history_" + key)
    control.setAccessibleName(title)
    column = QVBoxLayout()
    column.setSpacing(5)
    column.addWidget(setting_hint(title, parent))
    column.addWidget(control)
    container.addLayout(column, 1)


class ChatHistoryPageMixin:
    _CHAT_HISTORY_PAGE_SIZE = 50

    def _build_chat_history_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("chatHistoryPage")
        reset = self._history_reset_button = PushButton(
            FluentIcon.RETURN, _tr("SettingsWindow.chat_history_reset"), page,
        )
        reset.setFixedHeight(36)
        reset.clicked.connect(self._reset_chat_history_filters)
        layout = page_layout(
            page, _tr("SettingsWindow.chat_history_title"), _tr("SettingsWindow.chat_history_subtitle"),
            accent="#0ea5e9", name="History", header_action=reset,
        )
        # The result list owns the spare viewport space, independent of the
        # number of records. Only scroll the form when the filters need it.
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        layout.setAlignment(Qt.AlignmentFlag(0))
        filters = SettingsGroup(layout, _tr("SettingsWindow.chat_history_filters"), FluentIcon.HISTORY)
        row = QHBoxLayout()
        row.setSpacing(8)
        keyword = self._history_keyword_edit = LineEdit(filters.body)
        keyword.setClearButtonEnabled(True)
        keyword.setFixedHeight(36)
        keyword.setPlaceholderText(_tr("SettingsWindow.chat_history_keyword_placeholder"))
        keyword.setToolTip(keyword.placeholderText())
        _label_control(keyword, keyword.placeholderText(), "")
        find = QShortcut(QKeySequence.StandardKey.Find, page)
        find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.activated.connect(keyword.setFocus)
        find.activated.connect(keyword.selectAll)
        row.addWidget(keyword, 1)
        self._history_search_button = PrimaryPushButton(
            FluentIcon.SEARCH, _tr("SettingsWindow.chat_history_search"), filters.body,
        )
        self._history_search_button.setFixedHeight(36)
        self._history_search_button.clicked.connect(self._refresh_chat_history)
        row.addWidget(self._history_search_button)
        filters.body_layout.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(12)
        self._history_range_combo = SettingsNameComboBox(filters.body)
        for key in ("all", "today", "7d", "30d", "custom"):
            self._history_range_combo.add_choice(_tr("SettingsWindow.chat_history_date_" + key), key)
        _filter_field(row, filters.body, "date_range", self._history_range_combo)
        self._history_character_combo = self._make_history_combo(
            filters.body, _tr("SettingsWindow.chat_history_all_characters"),
        )
        _filter_field(row, filters.body, "character", self._history_character_combo)
        filters.body_layout.addLayout(row)

        dates = self._history_dates = AdaptiveRow(filters.body, 388, spacing=12)
        self._history_start_date = self._make_history_date_edit(dates)
        self._history_end_date = self._make_history_date_edit(dates)
        _filter_field(dates.row, dates, "start_date", self._history_start_date)
        _filter_field(dates.row, dates, "end_date", self._history_end_date)
        dates.hide()
        filters.body_layout.addWidget(dates)

        more = self._history_more_group = SettingsGroup(
            layout, _tr("SettingsWindow.chat_history_more_filters"), FluentIcon.FILTER, collapsible=True,
        )
        self._history_user_combo = self._make_history_combo(more.body, _tr("SettingsWindow.chat_history_all_users"))
        more.add_field(_tr("SettingsWindow.chat_history_user_identity"), self._history_user_combo)
        row = QHBoxLayout()
        row.setSpacing(12)
        self._history_role_combo = self._make_history_combo(more.body, _tr("SettingsWindow.chat_history_all_roles"))
        for key in ("user", "assistant", "system"):
            self._history_role_combo.add_choice(_tr("SettingsWindow.chat_history_role_" + key), key)
        _filter_field(row, more.body, "role", self._history_role_combo)
        self._history_source_combo = self._make_history_combo(more.body, _tr("SettingsWindow.chat_history_all_sources"))
        for key in ("private", "group"):
            self._history_source_combo.add_choice(_tr("SettingsWindow.chat_history_" + key), key)
        _filter_field(row, more.body, "chat_type", self._history_source_combo)
        more.body_layout.addLayout(row)
        self._update_history_filter_summary()

        summary_row = QHBoxLayout()
        self._history_summary_label = StrongBodyLabel(page)
        self._history_summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self._history_summary_label.setWordWrap(True)
        summary_row.addWidget(self._history_summary_label, 1)
        self._history_refresh_button = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.memory_refresh"), page)
        self._history_refresh_button.setFixedHeight(36)
        self._history_refresh_button.clicked.connect(self._refresh_chat_history)
        summary_row.addWidget(self._history_refresh_button)
        layout.addLayout(summary_row)

        self._history_list_view = ChatHistoryListView(page)
        self._history_list_view.setObjectName("chatHistoryList")
        self._history_list_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._history_list_view.setMinimumHeight(236)
        self._history_list_view.setAccessibleName(_tr("SettingsWindow.chat_history_title"))

        # 创建数据模型和代理
        self._history_data_model = ChatHistoryModel()
        self._history_delegate = ChatHistoryDelegate(self._history_list_view)
        self._history_list_view.setItemDelegate(self._history_delegate)

        # 创建 Qt 模型
        from PySide6.QtCore import QAbstractListModel

        class ListModel(QAbstractListModel):
            def __init__(self, parent=None):
                super().__init__(parent)
                self._items: list[dict] = []

            def rowCount(self, parent=QModelIndex()):
                return len(self._items)

            def data(self, index, role=Qt.ItemDataRole.DisplayRole):
                if not index.isValid() or index.row() >= len(self._items):
                    return None
                if role == Qt.ItemDataRole.UserRole:
                    return self._items[index.row()]
                return None

            def set_items(self, items: list[dict]):
                self.beginResetModel()
                # The pagination model separately owns and appends to its list.
                self._items = list(items)
                self.endResetModel()

            def append_items(self, items: list[dict]):
                if not items:
                    return
                begin = len(self._items)
                self.beginInsertRows(QModelIndex(), begin, begin + len(items) - 1)
                self._items.extend(items)
                self.endInsertRows()

            def clear(self):
                self.beginResetModel()
                self._items.clear()
                self.endResetModel()

        self._history_qmodel = ListModel()
        self._history_list_view.setModel(self._history_qmodel)

        # 连接加载更多信号
        self._history_list_view.load_more_requested.connect(self._load_more_chat_history)

        layout.addWidget(self._history_list_view, 1)

        self._history_db = None
        self._history_worker = None
        self._history_filter_worker = None
        self._history_retired_workers = []
        self._history_filter_cache = None
        self._history_loading_widget = None
        self._history_search_generation = 0
        self._history_loading_more = False
        self._history_search_timer = QTimer(page)
        self._history_search_timer.setSingleShot(True)
        self._history_search_timer.setInterval(350)
        self._history_search_timer.timeout.connect(self._refresh_chat_history)
        self._history_keyword_edit.textChanged.connect(
            lambda _text: self._history_search_timer.start()
        )
        self._history_keyword_edit.returnPressed.connect(self._refresh_chat_history)
        self._history_range_combo.currentIndexChanged.connect(self._on_history_range_changed)
        self._history_start_date.dateChanged.connect(self._on_history_custom_date_changed)
        self._history_end_date.dateChanged.connect(self._on_history_custom_date_changed)
        for combo in (
            self._history_character_combo,
            self._history_user_combo,
            self._history_role_combo,
            self._history_source_combo,
        ):
            combo.currentIndexChanged.connect(self._refresh_chat_history)

        self._style_chat_history_page(page)
        self._connect_theme_changed(lambda: self._style_chat_history_page(page))
        return page

    def _activate_chat_history_page(self):
        self._populate_chat_history_filters(force=False)
        self._refresh_chat_history()

    @staticmethod
    def _make_history_combo(parent, all_text: str):
        combo = SettingsNameComboBox(parent)
        combo.add_choice(all_text, "")
        return combo

    @staticmethod
    def _make_history_date_edit(parent):
        edit = DatePicker(parent, format=DatePicker.YYYY_MM_DD)
        edit.setMonthFormatter(_I18nMonthFormatter())
        edit.setDateFormat(DatePicker.YYYY_MM_DD)
        edit.setColumnWidth(0, 56)
        edit.setColumnWidth(1, 68)
        edit.setColumnWidth(2, 56)
        edit.setFixedHeight(36)
        edit.setMinimumWidth(170)
        edit.setDate(QDate.currentDate())
        return edit

    def _get_history_db(self):
        if self._history_db is None:
            self._history_db = DatabaseManager()
        return self._history_db

    def _history_user_labels(self) -> dict:
        labels = {}
        profiles = self._cfg.get_user_profiles() if self._cfg and hasattr(self._cfg, "get_user_profiles") else []
        for profile in profiles:
            key = str(profile.get("key", "") or "").strip()
            if not key:
                continue
            labels[key] = str(profile.get("name", "") or "").strip() or display_user_name(key) or key
        return labels

    def _populate_chat_history_filters(self, *, force: bool = False):
        if not force and self._history_filter_cache is not None:
            self._apply_filter_options(self._history_filter_cache)
            return
        self._start_history_filter_worker(
            {"action": "filters"},
            on_result=self._on_filter_options_loaded,
        )

    def _on_filter_options_loaded(self, options):
        self._history_filter_cache = options
        self._apply_filter_options(options)

    def _apply_filter_options(self, options):
        selected_character = self._history_character_combo.currentData()
        selected_user = self._history_user_combo.currentData()

        self._history_character_combo.blockSignals(True)
        self._history_character_combo.clear()
        self._history_character_combo.addItem(
            _tr("SettingsWindow.chat_history_all_characters", default="全部角色"),
            userData="",
        )
        known = set()
        for character in list(self._model_manager.characters) + options["characters"]:
            if not character or character in known:
                continue
            known.add(character)
            display = self._model_manager.get_display_name(character) or character
            self._history_character_combo.add_choice(display, character)
        index = self._history_character_combo.findData(selected_character)
        self._history_character_combo.setCurrentIndex(max(0, index))
        self._history_character_combo.blockSignals(False)

        user_labels = self._history_user_labels()
        self._history_user_combo.blockSignals(True)
        self._history_user_combo.clear()
        self._history_user_combo.addItem(
            _tr("SettingsWindow.chat_history_all_users", default="全部用户身份"),
            userData="",
        )
        for user_key in options["user_keys"]:
            self._history_user_combo.add_choice(
                user_labels.get(user_key) or display_user_name(user_key) or user_key, user_key,
            )
        index = self._history_user_combo.findData(selected_user)
        self._history_user_combo.setCurrentIndex(max(0, index))
        self._history_user_combo.blockSignals(False)
        self._update_history_filter_summary()

    def _update_history_filter_summary(self):
        combos = (self._history_user_combo, self._history_role_combo, self._history_source_combo)
        selected = [combo.currentText() for combo in combos if combo.currentData()]
        if self._history_user_combo.currentData():
            metrics = self._history_more_group.summary.fontMetrics()
            selected[0] = metrics.elidedText(selected[0], Qt.TextElideMode.ElideRight, 220)
        self._history_more_group.setSummary(
            "  ·  ".join(selected) if selected else _tr("SettingsWindow.chat_history_filter_hint")
        )

    def _on_history_range_changed(self, *_args):
        mode = self._history_range_combo.currentData() or "all"
        custom = mode == "custom"
        self._history_dates.setVisible(custom)
        if mode != "all":
            today = QDate.currentDate()
            if mode == "today":
                start = today
            elif mode == "7d":
                start = today.addDays(-6)
            elif mode == "30d":
                start = today.addDays(-29)
            else:
                start = self._history_start_date.date
            self._history_start_date.blockSignals(True)
            self._history_end_date.blockSignals(True)
            self._history_start_date.setDate(start)
            self._history_end_date.setDate(today)
            self._history_start_date.blockSignals(False)
            self._history_end_date.blockSignals(False)
        self._refresh_chat_history()

    def _on_history_custom_date_changed(self, *_args):
        if self._history_range_combo.currentData() == "custom":
            self._history_search_timer.start()

    def _history_date_bounds(self) -> tuple[str, str]:
        mode = self._history_range_combo.currentData() or "all"
        if mode == "all":
            return "", ""
        start = self._history_start_date.date
        end = self._history_end_date.date
        if start > end:
            start, end = end, start
        return start.toString("yyyy-MM-dd"), end.toString("yyyy-MM-dd")

    def _reset_chat_history_filters(self):
        self._history_keyword_edit.blockSignals(True)
        self._history_keyword_edit.clear()
        self._history_keyword_edit.blockSignals(False)
        for combo in (
            self._history_range_combo,
            self._history_character_combo,
            self._history_user_combo,
            self._history_role_combo,
            self._history_source_combo,
        ):
            combo.blockSignals(True)
            combo.setCurrentIndex(0)
            combo.blockSignals(False)
        self._on_history_range_changed()

    def _history_display_character(self, record: dict) -> str:
        character = str(record.get("character") or "")
        if character:
            return self._model_manager.get_display_name(character) or character
        group_key = str(record.get("group_key") or "")
        members = DatabaseManager._group_key_characters(group_key)
        names = [self._model_manager.get_display_name(member) or member for member in members]
        return "、".join(names) or group_key

    def _history_display_user(self, user_key: str) -> str:
        labels = self._history_user_labels()
        return labels.get(user_key) or display_user_name(user_key) or _tr(
            "SettingsWindow.chat_history_unknown_user",
            default="默认用户",
        )

    def _history_role_label(self, record: dict) -> str:
        role = record.get("role")
        if role == "user":
            return self._history_display_user(record.get("user_key", ""))
        if role == "system":
            return _tr("SettingsWindow.chat_history_role_system", default="系统")
        if record.get("source") == "group":
            speaker = re.match(r"^\s*【([^】]+)】", str(record.get("content") or ""))
            if speaker:
                return speaker.group(1).strip()
        return self._history_display_character(record)

    def _enrich_record(self, record: dict) -> dict:
        """为记录添加显示字段"""
        record["_display_character"] = self._history_display_character(record)
        record["_display_speaker"] = self._history_role_label(record)
        record["_display_user"] = self._history_display_user(record.get("user_key", ""))
        return record

    def _build_chat_history_query_params(self, offset: int = 0, skip_count: bool = False) -> dict:
        date_from, date_to = self._history_date_bounds()
        keyword = self._history_keyword_edit.text().strip()
        return {
            "action": "search",
            "keyword": keyword,
            "date_from": date_from,
            "date_to": date_to,
            "character": self._history_character_combo.currentData() or "",
            "user_key": self._history_user_combo.currentData() or "",
            "role": self._history_role_combo.currentData() or "",
            "source": self._history_source_combo.currentData() or "",
            "limit": self._CHAT_HISTORY_PAGE_SIZE,
            "offset": offset,
            "skip_count": skip_count,
        }

    @staticmethod
    def _chat_history_query_signature(params: dict) -> tuple:
        return (
            params.get("keyword", ""),
            params.get("date_from", ""),
            params.get("date_to", ""),
            params.get("character", ""),
            params.get("user_key", ""),
            params.get("role", ""),
            params.get("source", ""),
        )

    def _start_history_worker(self, params: dict, *, on_result, on_error=None):
        if self._history_worker is not None and self._history_worker.isRunning():
            self._history_worker.finished.disconnect()
            self._history_worker.error.disconnect()
            self._history_worker.requestInterruption()
            self._history_retired_workers.append(self._history_worker)
        worker = _ChatHistoryWorker(
            db_factory=lambda: DatabaseManager(),
            query_params=params,
            parent=self._history_list_view,
        )
        worker.finished.connect(on_result)
        worker.error.connect(on_error or self._on_history_query_error)
        worker.completed.connect(lambda current=worker: self._on_history_worker_completed(current))
        self._history_worker = worker
        worker.start()

    def _start_history_filter_worker(self, params: dict, *, on_result, on_error=None):
        if self._history_filter_worker is not None and self._history_filter_worker.isRunning():
            return
        worker = _ChatHistoryWorker(
            db_factory=lambda: DatabaseManager(),
            query_params=params,
            parent=self._history_list_view,
        )
        worker.finished.connect(on_result)
        worker.error.connect(on_error or self._on_history_query_error)
        worker.completed.connect(lambda current=worker: self._on_history_worker_completed(current))
        self._history_filter_worker = worker
        worker.start()

    def _on_history_worker_completed(self, worker):
        if self._history_worker is worker:
            self._history_worker = None
        if self._history_filter_worker is worker:
            self._history_filter_worker = None
        self._history_retired_workers = [
            item for item in self._history_retired_workers
            if item is not worker
        ]
        delete_thread_when_stopped(worker)

    def _on_history_query_error(self, msg: str):
        self._hide_history_loading()
        self._history_summary_label.setText(
            _tr("SettingsWindow.chat_history_error", default="查询出错：{error}", error=msg)
        )

    def _show_history_loading(self):
        self._hide_history_loading()
        self._history_summary_label.clear()
        ring = ProgressRing(self._history_list_view)
        ring.setFixedSize(36, 36)
        ring.setStrokeWidth(4)
        ring.setAlignment(Qt.AlignmentFlag.AlignCenter)
        container = QWidget(self._history_list_view)
        container.setObjectName("chatHistoryLoadingContainer")
        cl = QHBoxLayout(container)
        cl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cl.setContentsMargins(0, 24, 0, 24)
        cl.addWidget(ring)
        container.setFixedSize(self._history_list_view.viewport().size())
        container.show()
        self._history_loading_widget = container

    def _hide_history_loading(self):
        if self._history_loading_widget is not None:
            self._history_loading_widget.setParent(None)
            self._history_loading_widget.deleteLater()
            self._history_loading_widget = None

    def _update_summary_label(self):
        if self._history_data_model.total >= 0:
            self._history_summary_label.setText(_tr(
                "SettingsWindow.chat_history_result_count",
                default="找到 {total} 条，当前显示 {shown} 条",
                total=self._history_data_model.total,
                shown=self._history_data_model.shown_count,
            ))
        else:
            self._history_summary_label.setText(_tr(
                "SettingsWindow.chat_history_result_count_approx",
                default="当前显示 {shown} 条",
                shown=self._history_data_model.shown_count,
            ))

    def _refresh_chat_history(self, *_args):
        if not hasattr(self, "_history_list_view"):
            return
        self._history_search_timer.stop()
        self._update_history_filter_summary()
        self._history_search_generation += 1
        gen = self._history_search_generation
        params = self._build_chat_history_query_params(offset=0, skip_count=True)
        self._history_loading_more = False
        self._history_list_view.set_has_more(False)
        self._history_data_model.clear()
        self._history_qmodel.clear()
        self._show_history_loading()
        self._start_history_worker(
            params,
            on_result=lambda result, _gen=gen: self._on_refresh_finished(result, _gen),
        )

    def _on_refresh_finished(self, result, generation):
        if generation != self._history_search_generation:
            return
        self._hide_history_loading()
        keyword = self._history_keyword_edit.text().strip()
        records = result["records"]

        self._history_data_model.keyword = keyword
        self._history_data_model.set_result(result)
        self._history_delegate.set_keyword(keyword)

        if not records:
            self._history_summary_label.setText(
                _tr("SettingsWindow.chat_history_empty", default="没有找到符合条件的聊天记录。")
            )
        else:
            # 为每条记录添加显示字段
            enriched_records = [self._enrich_record(r) for r in records]
            self._history_data_model.append_records(enriched_records)
            self._history_qmodel.set_items(self._history_data_model.records)
            self._history_list_view.set_has_more(self._history_data_model.has_more)
            self._update_summary_label()

    def _load_more_chat_history(self):
        if self._history_loading_more:
            return
        if not self._history_data_model.has_more:
            return
        if self._history_data_model.total >= 0 and self._history_data_model.shown_count >= self._history_data_model.total:
            return

        params = self._build_chat_history_query_params(
            offset=self._history_data_model.shown_count, skip_count=True,
        )
        generation = self._history_search_generation
        offset = self._history_data_model.shown_count
        signature = self._chat_history_query_signature(params)
        self._history_loading_more = True
        self._start_history_worker(
            params,
            on_result=lambda result, _gen=generation, _offset=offset, _sig=signature: self._on_load_more_finished(
                result,
                _gen,
                _offset,
                _sig,
            ),
            on_error=lambda msg, _gen=generation: self._on_load_more_error(msg, _gen),
        )

    def _on_load_more_error(self, msg: str, generation: int):
        if generation == self._history_search_generation:
            self._history_loading_more = False
            self._on_history_query_error(msg)

    def _on_load_more_finished(self, result, generation: int, offset: int, signature: tuple):
        current_params = self._build_chat_history_query_params(
            offset=self._history_data_model.shown_count,
            skip_count=True,
        )
        if (
            generation != self._history_search_generation
            or offset != self._history_data_model.shown_count
            or signature != self._chat_history_query_signature(current_params)
        ):
            if generation == self._history_search_generation:
                self._history_loading_more = False
            return
        self._history_loading_more = False
        keyword = self._history_keyword_edit.text().strip()
        records = result["records"]
        self._history_data_model.total = result.get("total", self._history_data_model.total)
        self._history_data_model.has_more = result.get("has_more", False)
        self._history_delegate.set_keyword(keyword)

        if records:
            enriched_records = [self._enrich_record(r) for r in records]
            self._history_data_model.append_records(enriched_records)
            self._history_qmodel.append_items(enriched_records)
        else:
            self._history_data_model.has_more = False

        self._history_list_view.set_has_more(self._history_data_model.has_more)
        self._update_summary_label()

    def _style_chat_history_page(self, page: QWidget):
        self._history_delegate.update_theme(isDarkTheme())
        self._history_list_view.setStyleSheet("""
            QListView#chatHistoryList {
                background: transparent;
                border: none;
                outline: none;
            }
            QListView#chatHistoryList::item {
                background: transparent;
                border: none;
                padding: 0;
            }
        """)
        self._history_list_view.viewport().update()
