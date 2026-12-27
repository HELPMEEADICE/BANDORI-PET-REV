"""Relationship guide and per-user memory editor in the settings window."""

import html
import re

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QMessageBox, QScrollArea, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import ToolButton

from settings_window.constants import (
    GLOBAL_MEMORY_CHARACTER, MEMORY_KIND_LABELS, MEMORY_KIND_ORDER, BodyLabel, CheckBox, DatabaseManager,
    FluentContextTextEdit, FluentIcon, InfoBar, InfoBarPosition, PrimaryPushButton, ProgressBar,
    PushButton, Slider, StrongBodyLabel, _fluent_scrollbar_qss, _tr, affection_label, display_user_name,
    isDarkTheme, mood_label, role_character_from_user_key, user_key_from_config,
)
from settings_window.setting_cards import SettingsGroup, SettingsNameComboBox, page_layout, setting_hint


def _readable(text):
    """Give labels break points in unbroken strings. The editor keeps the original text."""
    return re.sub(r"(\S{24})(?=\S)", r"\1" + "\u200b", text)


def _memory_label(parent, text="", *, strong=False):
    label = (StrongBodyLabel if strong else BodyLabel)(parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    return label


class _MemoryRow(QWidget):
    """Keep the action for editing distinct from the bulk selection checkbox."""

    def __init__(self, parent, activate):
        super().__init__(parent)
        self._activate = activate
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self._activate()
            event.accept()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._activate()
            event.accept()
        else:
            super().mousePressEvent(event)


class _RelationshipStats(QWidget):
    """Stack the captions above values when two columns would split the text."""

    def __init__(self, parent):
        super().__init__(parent)
        self.lines = []

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()

    def arrange(self):
        widths = (caption.fontMetrics().horizontalAdvance(caption.text())
                  + score.fontMetrics().horizontalAdvance(score.text()) + line.spacing()
                  for line, caption, score in self.lines)
        stacked = max(widths, default=0) * 2 + self.layout().horizontalSpacing() > self.width()
        direction = QHBoxLayout.Direction
        for line, _, score in self.lines:
            line.setDirection(direction.TopToBottom if stacked else direction.LeftToRight)
            score.setAlignment(Qt.AlignmentFlag.AlignLeft if stacked else Qt.AlignmentFlag.AlignRight)


class MemoryPageMixin:
    """Mixin providing memory editor and relationship guide pages for SettingsWindow."""

    def _sync_memory_characters(self, combo, *, include_global=False):
        # A download can replace the model manager while either page is hidden.
        choices = [(key, self._model_manager.get_display_name(key)) for key in self._model_manager.characters]
        if choices == getattr(combo, "_memory_choices", None):
            return
        selected = combo.currentData() or self._current_char or self._selected_list_character
        with QSignalBlocker(combo):
            combo.clear()
            if include_global:
                combo.add_choice(_tr("SettingsWindow.memory_global_profile"), GLOBAL_MEMORY_CHARACTER)
            for key, name in choices:
                combo.add_choice(name, key)
            index = combo.findData(selected)
            if combo.count():
                combo.setCurrentIndex(index if index >= 0 else int(include_global and bool(choices)))
        combo._memory_choices = choices

    def _build_relationship_guide_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("relationshipGuidePage")
        layout = page_layout(
            page, _tr("SettingsWindow.relationship_guide_title"), _tr("SettingsWindow.relationship_guide_subtitle"),
            accent="#06b6d4", name="RelationshipGuide",
        )
        for topic, icon in (
            ("affection", FluentIcon.HEART),
            ("trust", FluentIcon.CERTIFICATE),
            ("familiarity", FluentIcon.PEOPLE),
            ("mood", FluentIcon.EMOJI_TAB_SYMBOLS),
            ("memory", FluentIcon.LIBRARY),
            ("pov", FluentIcon.FINGERPRINT),
            ("commands", FluentIcon.COMMAND_PROMPT),
        ):
            key = f"SettingsWindow.relationship_guide_{topic}"
            group = SettingsGroup(
                layout, _tr(key + "_title"), icon, collapsible=True,
                expanded=topic == "affection", summary=_tr(key + "_hint"),
            )
            text = _memory_label(group.body, _tr(key + "_body"))
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            group.body_layout.addWidget(text)
        return page

    def _build_memory_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("memoryPage")
        refresh = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.memory_refresh"), page)
        refresh.setFixedHeight(36)
        refresh.clicked.connect(lambda: self._refresh_memory_page())
        layout = page_layout(
            page, _tr("SettingsWindow.memory_title"), _tr("SettingsWindow.memory_subtitle"),
            accent="#10b981", name="Memory", header_action=refresh,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self._build_memory_scope(layout)
        self._build_memory_list(layout)
        self._build_memory_editor(layout)
        self._build_memory_commands(layout)
        self._style_memory_page(page)
        self._connect_theme_changed(lambda: self._style_memory_page(page))
        # _on_nav_selected refreshes the list both on initial activation and on return.
        return page

    def _build_memory_scope(self, layout):
        guide = ToolButton(FluentIcon.HELP, layout.parentWidget())
        guide.setToolTip(_tr("SettingsWindow.nav_relationship_guide"))
        guide.setAccessibleName(guide.toolTip())
        guide.setFixedSize(36, 36)
        guide.clicked.connect(lambda: self._on_nav_selected("relationship_guide"))
        group = self._memory_scope_group = SettingsGroup(
            layout, _tr("SettingsWindow.memory_scope"), FluentIcon.PEOPLE, header_action=guide,
        )
        self._memory_user_label = group.summary
        combo = self._memory_character_combo = SettingsNameComboBox(group.body)
        combo.setAccessibleName(_tr("SettingsWindow.memory_character"))
        self._sync_memory_characters(combo, include_global=True)
        combo.currentIndexChanged.connect(lambda: self._refresh_memory_page())
        group.body_layout.addWidget(combo)

        self._memory_global_hint = setting_hint(_tr("SettingsWindow.memory_global_hint"), group.body)
        group.body_layout.addWidget(self._memory_global_hint)
        status = self._memory_status_panel = _RelationshipStats(group.body)
        group.body_layout.addWidget(status)
        stats = QGridLayout(status)
        stats.setContentsMargins(0, 0, 0, 0)
        stats.setHorizontalSpacing(20)
        stats.setVerticalSpacing(8)
        for index, key in enumerate(("affection", "trust", "familiarity", "mood")):
            row, col = divmod(index, 2)
            caption = _tr("SettingsWindow.memory_" + key)
            line = QHBoxLayout()
            line.setSpacing(6)
            label = _memory_label(status, caption)
            line.addWidget(label, 1)
            score = _memory_label(status, strong=True)
            line.addWidget(score)
            status.lines.append((line, label, score))
            stats.addLayout(line, row * 2, col)
            stats.setColumnStretch(col, 1)
            bar = ProgressBar(status)
            bar.setAccessibleName(caption)
            bar.setRange(0, 100)
            bar.setFixedHeight(5)
            bar.setCustomBarColor("#068561", "#35d6a5")
            stats.addWidget(bar, row * 2 + 1, col)
            setattr(self, f"_memory_{key}_value", score)
            setattr(self, f"_memory_{key}_bar", bar)
        self._memory_updated_value = setting_hint("", status)
        stats.addWidget(self._memory_updated_value, 4, 0, 1, 2)

    def _build_memory_list(self, layout):
        new = PushButton(FluentIcon.ADD, _tr("SettingsWindow.memory_new"), layout.parentWidget())
        new.setFixedHeight(36)
        new.clicked.connect(self._start_new_memory)
        group = self._memory_list_group = SettingsGroup(
            layout, _tr("SettingsWindow.memory_list_title"), FluentIcon.LIBRARY, header_action=new,
        )
        self._memory_count_label = group.summary
        scroll = self._memory_list_scroll = QScrollArea(group.body)
        scroll.setObjectName("memoryListScroll")
        scroll.setAccessibleName(_tr("SettingsWindow.memory_list_title"))
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._memory_list_container = QWidget(scroll)
        self._memory_list_container.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._memory_list_layout = QVBoxLayout(self._memory_list_container)
        self._memory_list_layout.setContentsMargins(0, 0, 0, 0)
        self._memory_list_layout.setSpacing(6)
        scroll.setWidget(self._memory_list_container)
        group.body_layout.addWidget(scroll)

        toolbar = QHBoxLayout()
        select = self._memory_select_all_check = CheckBox(_tr("SettingsWindow.memory_select_all"), group.body)
        select.setTristate(True)
        select.stateChanged.connect(self._toggle_all_memory_selection)
        remove = self._memory_batch_delete_btn = PushButton(
            FluentIcon.DELETE, _tr("SettingsWindow.memory_delete_selected"), group.body,
        )
        remove.setFixedHeight(36)
        remove.clicked.connect(self._delete_selected_memory_items)
        toolbar.addWidget(select)
        toolbar.addStretch()
        toolbar.addWidget(remove)
        group.body_layout.addLayout(toolbar)

    def _build_memory_editor(self, layout):
        group = self._memory_editor_group = SettingsGroup(
            layout, _tr("SettingsWindow.memory_editor_title"), FluentIcon.EDIT,
            summary=_tr("SettingsWindow.memory_editor_hint"),
        )
        combo = self._memory_kind_combo = SettingsNameComboBox(group.body)
        for kind in MEMORY_KIND_ORDER:
            combo.add_choice(self._memory_kind_label(kind), kind)
        combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        group.add_row(_tr("SettingsWindow.memory_kind"), combo)
        combo.setFixedWidth(196)
        slider = self._memory_importance_slider = Slider(Qt.Orientation.Horizontal, group.body)
        slider.setRange(1, 100)
        slider.setSingleStep(1)
        slider.setValue(70)
        self._memory_importance_value = BodyLabel("70", group.body)
        slider.valueChanged.connect(lambda value: self._memory_importance_value.setText(str(value)))
        group.add_slider(_tr("SettingsWindow.memory_importance"), slider, self._memory_importance_value)

        edit = self._memory_content = FluentContextTextEdit(group.body)
        edit.setPlaceholderText(_tr("SettingsWindow.memory_content_placeholder"))
        edit.setAccessibleName(_tr("SettingsWindow.memory_editor_title"))
        edit.setAcceptRichText(False)
        edit.setTabChangesFocus(True)
        edit.setFixedHeight(110)
        group.body_layout.addWidget(edit)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        save = self._memory_save_btn = PrimaryPushButton(
            FluentIcon.SAVE, _tr("SettingsWindow.memory_save"), group.body,
        )
        save.setFixedHeight(36)
        save.clicked.connect(self._save_memory_item)
        remove = self._memory_delete_btn = PushButton(FluentIcon.DELETE, _tr("SettingsWindow.memory_delete"), group.body)
        remove.setFixedHeight(36)
        remove.clicked.connect(self._delete_memory_item)
        actions.addWidget(save, 1)
        actions.addWidget(remove)
        group.body_layout.addLayout(actions)

    def _build_memory_commands(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.memory_commands_title"), FluentIcon.COMMAND_PROMPT,
            collapsible=True, summary="@memory  ·  @status  ·  @remember  ·  @forget",
        )
        for index, command in enumerate((
            "memory", "status", "remember", "forget", "affection", "trust", "familiarity", "mood",
        )):
            if index:
                group.divider()
            line = _memory_label(group.body, _tr("SettingsWindow.memory_command_" + command))
            line.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            group.body_layout.addWidget(line)

    def _memory_database(self) -> DatabaseManager:
        if self._memory_db is None:
            self._memory_db = DatabaseManager()
        return self._memory_db

    @staticmethod
    def _memory_kind_label(kind: str) -> str:
        return _tr(
            f"SettingsWindow.memory_kind_{kind}",
            default=MEMORY_KIND_LABELS.get(kind, kind or "note"),
        )

    def _selected_memory_character(self) -> str:
        if not hasattr(self, "_memory_character_combo"):
            return self._current_char or (self._model_manager.characters[0] if self._model_manager.characters else "")
        character = self._memory_character_combo.itemData(self._memory_character_combo.currentIndex())
        return character or self._current_char or (self._model_manager.characters[0] if self._model_manager.characters else "")

    def _memory_page_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_memory_character_combo",
                "_memory_user_label",
                "_memory_affection_value",
                "_memory_trust_value",
                "_memory_familiarity_value",
                "_memory_mood_value",
                "_memory_updated_value",
                "_memory_affection_bar",
                "_memory_trust_bar",
                "_memory_familiarity_bar",
                "_memory_mood_bar",
                "_memory_list_layout",
                "_memory_count_label",
                "_memory_select_all_check",
                "_memory_batch_delete_btn",
                "_memory_kind_combo",
                "_memory_importance_slider",
                "_memory_content",
                "_memory_delete_btn",
            )
        )

    def _memory_item_meta(self, memory: dict) -> str:
        importance = int(memory.get("importance") or 0)
        updated_at = memory.get("updated_at") or memory.get("created_at") or ""
        if updated_at:
            return _tr(
                "SettingsWindow.memory_item_meta",
                default="重要度 {importance} · 更新于 {time}",
                importance=importance,
                time=updated_at,
            )
        return _tr(
            "SettingsWindow.memory_item_meta_no_time",
            default="重要度 {importance}",
            importance=importance,
        )

    def _memory_user_display(self, user_key: str) -> str:
        role_character = role_character_from_user_key(user_key)
        if role_character:
            role_name = self._model_manager.get_display_name(role_character)
            return _tr("Relationship.role_user_display", role=role_name)
        if self._cfg and hasattr(self._cfg, "get_user_profiles"):
            for profile in self._cfg.get_user_profiles():
                if profile.get("key") == user_key:
                    return profile.get("name", "") or _tr("SettingsWindow.memory_default_user")
        return display_user_name(user_key)

    def _set_memory_kind(self, kind: str):
        for index in range(self._memory_kind_combo.count()):
            if self._memory_kind_combo.itemData(index) == kind:
                self._memory_kind_combo.setCurrentIndex(index)
                return
        self._memory_kind_combo.setCurrentIndex(0)

    @staticmethod
    def _memory_check_state(state) -> Qt.CheckState:
        try:
            return Qt.CheckState(state)
        except (TypeError, ValueError):
            return state

    def _clear_memory_list_layout(self):
        while self._memory_list_layout.count():
            item = self._memory_list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                widget.deleteLater()

    def _repolish_memory_row(self, row: QWidget):
        row.style().unpolish(row)
        row.style().polish(row)
        row.update()

    def _sync_memory_row_selection(self):
        selected_id = int(getattr(self, "_selected_memory_id", 0) or 0)
        for memory_id, (row, _check) in getattr(self, "_memory_row_widgets", {}).items():
            row.setProperty("selected", memory_id == selected_id)
            self._repolish_memory_row(row)

    def _update_memory_bulk_actions(self):
        memories = getattr(self, "_memory_items", [])
        memory_ids = {int(item.get("id") or 0) for item in memories if item.get("id")}
        selected_ids = set(getattr(self, "_selected_memory_ids", set())) & memory_ids
        self._selected_memory_ids = selected_ids

        count = len(memories)
        selected_count = len(selected_ids)
        self._memory_list_group.setSummary(
            _tr(
                "SettingsWindow.memory_list_count",
                default="{count} 条记忆 · 已选择 {selected} 条",
                count=count,
                selected=selected_count,
            )
        )
        self._memory_batch_delete_btn.setEnabled(selected_count > 0)
        self._memory_select_all_check.setEnabled(count > 0)

        self._memory_select_all_check.blockSignals(True)
        if not count or selected_count == 0:
            self._memory_select_all_check.setCheckState(Qt.CheckState.Unchecked)
        elif selected_count == count:
            self._memory_select_all_check.setCheckState(Qt.CheckState.Checked)
        else:
            self._memory_select_all_check.setCheckState(Qt.CheckState.PartiallyChecked)
        self._memory_select_all_check.blockSignals(False)

    def _render_memory_list(self):
        self._clear_memory_list_layout()
        self._memory_row_widgets = {}
        self._selected_memory_ids = set(getattr(self, "_selected_memory_ids", set()))
        valid_ids = {int(item.get("id") or 0) for item in self._memory_items if item.get("id")}
        self._selected_memory_ids &= valid_ids

        self._memory_list_scroll.setFixedHeight(214 if self._memory_items else 56)
        if not self._memory_items:
            empty = setting_hint(_tr("SettingsWindow.memory_no_items"), self._memory_list_container)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._memory_list_layout.addWidget(empty)
            self._update_memory_bulk_actions()
            return

        for memory in self._memory_items:
            memory_id = int(memory.get("id") or 0)
            row = _MemoryRow(self._memory_list_container, lambda mid=memory_id: self._select_memory_item_by_id(mid))
            row.setObjectName("memoryListRow")
            row.setProperty("selected", memory_id == int(getattr(self, "_selected_memory_id", 0) or 0))
            row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            original = str(memory.get("content") or _tr("SettingsWindow.memory_empty_content"))
            row.setToolTip(f"<qt>{html.escape(original)}</qt>")
            row.setAccessibleName(original)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(10, 8, 10, 8)
            row_layout.setSpacing(10)

            check = CheckBox(row)
            check.setAccessibleName(original)
            check.setFixedWidth(24)
            check.setChecked(memory_id in self._selected_memory_ids)
            check.stateChanged.connect(lambda state, mid=memory_id: self._update_memory_selection(mid, state))
            row_layout.addWidget(check, alignment=Qt.AlignmentFlag.AlignTop)

            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(3)
            kind = self._memory_kind_label(memory.get("kind", "note"))
            meta = setting_hint(f"{kind}  ·  {self._memory_item_meta(memory)}", row)
            content = _memory_label(row, _readable(original))
            content.setObjectName("memoryRowContent")
            text_col.addWidget(meta)
            text_col.addWidget(content)
            row_layout.addLayout(text_col, 1)

            self._memory_list_layout.addWidget(row)
            self._memory_row_widgets[memory_id] = (row, check)

        self._memory_list_layout.addStretch()
        self._update_memory_bulk_actions()

    def _update_memory_selection(self, memory_id: int, state):
        selected_ids = set(getattr(self, "_selected_memory_ids", set()))
        if self._memory_check_state(state) == Qt.CheckState.Checked:
            selected_ids.add(memory_id)
        else:
            selected_ids.discard(memory_id)
        self._selected_memory_ids = selected_ids
        self._update_memory_bulk_actions()

    def _toggle_all_memory_selection(self, state):
        check_state = self._memory_check_state(state)
        if check_state == Qt.CheckState.PartiallyChecked:
            check_state = Qt.CheckState.Checked
        if check_state == Qt.CheckState.Checked:
            selected_ids = {int(item.get("id") or 0) for item in self._memory_items if item.get("id")}
        else:
            selected_ids = set()
        self._selected_memory_ids = selected_ids
        for memory_id, (_row, check) in getattr(self, "_memory_row_widgets", {}).items():
            check.blockSignals(True)
            check.setChecked(memory_id in selected_ids)
            check.blockSignals(False)
        self._update_memory_bulk_actions()

    def _memory_editor_values(self):
        return (self._memory_kind_combo.currentData(), self._memory_importance_slider.value(),
                self._memory_content.toPlainText())

    def _load_memory_item(self, memory_id: int):
        self._selected_memory_id = int(memory_id or 0)
        memory = next((item for item in self._memory_items if item.get("id") == self._selected_memory_id), None)
        if memory:
            self._set_memory_kind(memory.get("kind", "note"))
            self._memory_importance_slider.setValue(max(1, min(100, int(memory.get("importance") or 50))))
            self._memory_content.setPlainText(memory.get("content", "") or "")
            self._memory_delete_btn.setEnabled(True)
        else:
            self._set_memory_kind("profile")
            self._memory_importance_slider.setValue(70)
            self._memory_content.clear()
            self._memory_delete_btn.setEnabled(False)
        self._memory_editor_baseline = self._memory_editor_values()
        self._sync_memory_row_selection()

    def _select_memory_item_by_id(self, memory_id: int):
        if not self._memory_page_ready():
            return
        if memory_id != self._selected_memory_id:
            self._load_memory_item(memory_id)
        self._memory_content.setFocus()
        self._page_scroll.ensureWidgetVisible(self._memory_content, 0, 88)

    def _refresh_memory_page(self, prefer_memory_id: int | None = None):
        if not self._memory_page_ready():
            return
        self._sync_memory_characters(self._memory_character_combo, include_global=True)
        character = self._selected_memory_character()
        if not character:
            return
        db = self._memory_database()
        user_key = user_key_from_config(self._cfg)
        user_display = self._memory_user_display(user_key) or _tr("SettingsWindow.memory_default_user")
        is_global = character == GLOBAL_MEMORY_CHARACTER

        if hasattr(self, "_memory_status_panel"):
            self._memory_status_panel.setVisible(not is_global)
        if hasattr(self, "_memory_global_hint"):
            self._memory_global_hint.setVisible(is_global)

        self._memory_scope_group.setSummary(_readable(_tr("SettingsWindow.memory_current_user", display=user_display)))
        if not is_global:
            state = db.get_relationship_state(character, user_key)
            self._memory_affection_value.setText(
                _tr(
                    "SettingsWindow.memory_affection_value",
                    value=state["affection"],
                    label=affection_label(state["affection"]),
                )
            )
            self._memory_trust_value.setText(_tr("SettingsWindow.memory_score_value", value=state["trust"]))
            self._memory_familiarity_value.setText(_tr("SettingsWindow.memory_score_value", value=state["familiarity"]))
            self._memory_mood_value.setText(
                _tr(
                    "SettingsWindow.memory_mood_value",
                    mood=mood_label(state["mood"]),
                    value=state["mood_intensity"],
                )
            )
            self._memory_affection_bar.setValue(int(state["affection"]))
            self._memory_trust_bar.setValue(int(state["trust"]))
            self._memory_familiarity_bar.setValue(int(state["familiarity"]))
            self._memory_mood_bar.setValue(int(state["mood_intensity"]))
            updated_at = state.get("updated_at") or _tr("SettingsWindow.memory_never_updated")
            self._memory_updated_value.setText(_tr("SettingsWindow.memory_updated_at", time=updated_at))
            self._memory_status_panel.arrange()

        self._memory_items = db.get_character_memories(character, user_key, limit=100)
        target_id = self._selected_memory_id if prefer_memory_id is None else int(prefer_memory_id or 0)
        valid_ids = {int(item.get("id") or 0) for item in self._memory_items if item.get("id")}
        if target_id not in valid_ids:
            target_id = 0
        # Navigation and unrelated saves can refresh a hidden page. Keep local
        # edits only while the same profile, character and record are selected.
        context = (character, user_key)
        same_scope = getattr(self, "_memory_scope", None) == context
        preserve = (same_scope and prefer_memory_id is None and target_id == self._selected_memory_id
                    and self._memory_editor_values() != self._memory_editor_baseline)
        if not same_scope:
            self._selected_memory_ids = set()
        self._memory_scope = context
        self._selected_memory_id = target_id
        self._render_memory_list()
        if not preserve:
            self._load_memory_item(target_id)

    def _start_new_memory(self):
        if not self._memory_page_ready():
            return
        self._load_memory_item(0)
        self._memory_content.setFocus()
        self._page_scroll.ensureWidgetVisible(self._memory_content, 0, 88)

    def _save_memory_item(self):
        if not self._memory_page_ready():
            return
        content = self._memory_content.toPlainText().strip()
        if not content:
            InfoBar.warning(
                _tr("SettingsWindow.memory_empty_title"),
                _tr("SettingsWindow.memory_empty_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        character = self._selected_memory_character()
        user_key = user_key_from_config(self._cfg)
        kind = self._memory_kind_combo.itemData(self._memory_kind_combo.currentIndex()) or "note"
        importance = self._memory_importance_slider.value()
        try:
            if self._selected_memory_id:
                saved = self._memory_database().update_character_memory(
                    self._selected_memory_id,
                    character,
                    user_key,
                    kind,
                    content,
                    importance,
                )
                memory_id = self._selected_memory_id if saved else 0
            else:
                memory_id = 0
            if not memory_id:
                memory_id = self._memory_database().add_character_memory(
                    character,
                    user_key,
                    kind,
                    content,
                    importance,
                )
            self._refresh_memory_page(memory_id)
            InfoBar.success(
                _tr("SettingsWindow.memory_saved_title"),
                _tr("SettingsWindow.memory_saved_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.memory_failed_title"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )

    def _delete_memory_item(self):
        if not self._memory_page_ready() or not self._selected_memory_id:
            return
        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.memory_delete_confirm_title"),
            _tr("SettingsWindow.memory_delete_confirm_content"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        character = self._selected_memory_character()
        user_key = user_key_from_config(self._cfg)
        try:
            self._memory_database().delete_character_memory(self._selected_memory_id, character, user_key)
            self._selected_memory_id = 0
            self._refresh_memory_page(0)
            InfoBar.success(
                _tr("SettingsWindow.memory_deleted_title"),
                _tr("SettingsWindow.memory_deleted_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.memory_failed_title"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )

    def _delete_selected_memory_items(self):
        if not self._memory_page_ready():
            return
        selected_ids = set(getattr(self, "_selected_memory_ids", set()))
        if not selected_ids:
            return
        count = len(selected_ids)
        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.memory_delete_selected_confirm_title", default="确认批量删除"),
            _tr(
                "SettingsWindow.memory_delete_selected_confirm_content",
                default="将删除所选 {count} 条长期记忆，删除后不会再进入聊天上下文。是否继续？",
                count=count,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        character = self._selected_memory_character()
        user_key = user_key_from_config(self._cfg)
        try:
            deleted = self._memory_database().delete_character_memories(selected_ids, character, user_key)
            editing_deleted_item = self._selected_memory_id in selected_ids
            self._selected_memory_ids = set()
            self._refresh_memory_page(0 if editing_deleted_item else None)
            InfoBar.success(
                _tr("SettingsWindow.memory_deleted_title"),
                _tr(
                    "SettingsWindow.memory_deleted_selected_content",
                    default="已删除 {count} 条长期记忆。",
                    count=deleted,
                ),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.memory_failed_title"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )

    def _style_memory_page(self, page: QWidget):
        dark = isDarkTheme()
        page.setStyleSheet(f"""
            QScrollArea#memoryListScroll, QScrollArea#memoryListScroll > QWidget > QWidget {{
                background: transparent;
                border: none;
            }}
            QWidget#memoryListRow {{
                background: {"#303030" if dark else "#f7f7f7"};
                border: 1px solid {"#414141" if dark else "#e6e6e6"};
                border-radius: 7px;
            }}
            QWidget#memoryListRow:hover {{
                background: {"#383838" if dark else "#eeeeee"};
            }}
            QWidget#memoryListRow[selected="true"] {{
                background: {"#1f3933" if dark else "#e1f6ed"};
                border-color: {"#438878" if dark else "#79bda7"};
            }}
            QWidget#memoryListRow:focus {{
                border-color: {"#d4d4d4" if dark else "#424242"};
            }}
            QTextEdit {{
                background: {"#303030" if dark else "#ffffff"};
                color: {"#f3f3f6" if dark else "#202126"};
                border: 1px solid {"#505050" if dark else "#d0d0d0"};
                border-radius: 5px;
                padding: 6px 10px;
                font-size: 14px;
            }}
            QTextEdit:focus {{
                border-color: {"#c2c6cb" if dark else "#54595f"};
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """)
