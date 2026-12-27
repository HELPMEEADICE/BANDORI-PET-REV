"""Per-character conversation album, with independently expandable history sections."""

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from settings_window.constants import (
    FluentIcon, PushButton, _tr, display_user_name, user_key_from_config,
)
from settings_window.pages.memory import _memory_label, _readable
from settings_window.setting_cards import SettingsGroup, SettingsNameComboBox, page_layout, setting_hint


class MemoryAlbumPageMixin:
    """Mixin providing the per-character conversation memory album page."""

    def _build_memory_album_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("memoryAlbumPage")
        refresh = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.memory_refresh"), page)
        refresh.setFixedHeight(36)
        refresh.clicked.connect(self._refresh_memory_album_page)
        layout = page_layout(
            page, _tr("SettingsWindow.memory_album_title"), _tr("SettingsWindow.memory_album_subtitle"),
            name="MemoryAlbum", accent="#0ea5e9", header_action=refresh,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        recent = self._memory_album_summary_panel = SettingsGroup(
            layout, _tr("SettingsWindow.memory_album_recent_title"), FluentIcon.CHAT,
        )
        self._memory_album_user_label = recent.summary
        combo = self._memory_album_character_combo = SettingsNameComboBox(recent.body)
        combo.setAccessibleName(_tr("SettingsWindow.memory_album_character"))
        self._sync_memory_characters(combo)
        combo.currentIndexChanged.connect(self._refresh_memory_album_page)
        recent.body_layout.addWidget(combo)
        self._memory_album_summary_label = _memory_label(recent.body)
        recent.body_layout.addWidget(self._memory_album_summary_label)
        self._memory_album_download = PushButton(
            FluentIcon.DOWNLOAD, _tr("SettingsWindow.nav_download_management"), recent.body,
        )
        self._memory_album_download.clicked.connect(lambda: self._on_nav_selected("download_management"))
        recent.body_layout.addWidget(self._memory_album_download, 0, Qt.AlignmentFlag.AlignLeft)

        # Reuse the window's scroll area so expanded history stays in the same scroll flow.
        self._memory_album_favorites_panel = SettingsGroup(
            layout, _tr("SettingsWindow.memory_album_favorites_title"), FluentIcon.HEART, collapsible=True,
        )
        self._memory_album_favorites_layout = self._memory_album_favorites_panel.body_layout
        self._memory_album_chain_panel = SettingsGroup(
            layout, _tr("SettingsWindow.memory_album_chain_title"), FluentIcon.MESSAGE, collapsible=True,
        )
        self._memory_album_chain_layout = self._memory_album_chain_panel.body_layout
        self._memory_album_timeline_panel = SettingsGroup(
            layout, _tr("SettingsWindow.memory_album_timeline_title"), FluentIcon.CALENDAR, collapsible=True,
        )
        self._memory_album_timeline_layout = self._memory_album_timeline_panel.body_layout
        return page

    def _memory_album_page_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_memory_album_character_combo",
                "_memory_album_user_label",
                "_memory_album_summary_label",
                "_memory_album_favorites_layout",
                "_memory_album_chain_layout",
                "_memory_album_timeline_layout",
            )
        )

    def _selected_memory_album_character(self) -> str:
        if not hasattr(self, "_memory_album_character_combo"):
            return self._current_char or (self._model_manager.characters[0] if self._model_manager.characters else "")
        character = self._memory_album_character_combo.itemData(self._memory_album_character_combo.currentIndex())
        return character or self._current_char or (self._model_manager.characters[0] if self._model_manager.characters else "")

    @staticmethod
    def _clear_album_layout(layout: QVBoxLayout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget:
                widget.hide()
                widget.deleteLater()
            elif child_layout:
                MemoryAlbumPageMixin._clear_album_layout(child_layout)

    @staticmethod
    def _album_clean_content(content: str) -> str:
        text = re.sub(r"\s+", " ", str(content or "")).strip()
        text = re.sub(r"^【[^】]{1,32}】\s*", "", text)
        text = re.sub(r"^收藏语句[：:]\s*", "", text)
        return text

    @staticmethod
    def _album_trim(text: str, limit: int = 96) -> str:
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        if len(text) > limit:
            return text[:limit].rstrip() + "..."
        return text

    @staticmethod
    def _album_date_time(value: str) -> tuple[str, str]:
        text = str(value or "").strip()
        date = text[:10] if len(text) >= 10 else text
        time = text[11:16] if len(text) >= 16 else ""
        return date, time

    def _memory_album_character_aliases(self, character: str) -> list[str]:
        aliases = [character]
        display = self._model_manager.get_display_name(character)
        if display and display not in aliases:
            aliases.append(display)
        return aliases

    def _album_message_label(self, role: str, speaker: str = "", user_display: str = "", character_name: str = "") -> str:
        if role == "user":
            return user_display or _tr("ChatWindow.you", default="你")
        if speaker:
            return speaker
        return character_name or _tr("ChatWindow.ai", default="AI")

    def _album_message_line(self, message: dict, user_display: str, character_name: str, limit: int = 96) -> str:
        label = self._album_message_label(
            str(message.get("role") or ""),
            str(message.get("speaker") or ""),
            user_display,
            character_name,
        )
        content = self._album_trim(self._album_clean_content(message.get("content", "")), limit)
        return f"{label}：{content}" if content else label

    def _album_summary_text(self, character: str, messages: list[dict], favorites: list[dict], user_display: str = "") -> str:
        if not messages and not favorites:
            return _tr("SettingsWindow.memory_album_no_recent")
        name = self._model_manager.get_display_name(character)
        user_messages = [m for m in messages if m.get("role") == "user"]
        topics = [self._album_clean_content(m.get("content"))[:48] for m in user_messages[-4:]]
        latest = self._album_date_time(messages[-1].get("created_at")) if messages else ()
        lines = [
            _tr("SettingsWindow.memory_album_activity", user=user_display or _tr("ChatWindow.you"),
                name=name, user_count=len(user_messages),
                assistant_count=sum(m.get("role") == "assistant" for m in messages)),
            _tr("SettingsWindow.memory_updated_at",
                time=" ".join(filter(None, latest)) or _tr("SettingsWindow.memory_never_updated")),
        ]
        if favorites:
            lines[0] += "  ·  " + _tr("SettingsWindow.memory_album_summary_favorites", count=len(favorites))
        if any(topics):
            lines.append(_tr("SettingsWindow.memory_album_topics", topics="  /  ".join(filter(None, topics))))
        return "\n".join(lines)

    def _album_add_row(self, section, title: str, meta: str, body: str = ""):
        if section.body_layout.count():
            section.divider()
        row = QWidget(section.body)
        row.setObjectName("memoryAlbumRow")
        column = QVBoxLayout(row)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        column.addWidget(_memory_label(row, _readable(title), strong=True))
        if meta:
            column.addWidget(setting_hint(_readable(meta), row))
        if body:
            column.addWidget(_memory_label(row, _readable(body)))
        section.body_layout.addWidget(row)

    def _show_album_favorites(self):
        section = self._memory_album_favorites_panel
        self._clear_album_layout(section.body_layout)
        if not self._album_favorites:
            section.body_layout.addWidget(setting_hint(_tr("SettingsWindow.memory_album_no_favorites"), section.body))
            return
        for item in self._album_favorites[:self._album_favorite_limit]:
            content = self._album_clean_content(item.get("content"))
            meta = item.get("updated_at") or item.get("created_at") or ""
            self._album_add_row(section, content, meta)
        if len(self._album_favorites) > self._album_favorite_limit:
            more = PushButton(FluentIcon.MORE, _tr("SettingsWindow.memory_album_more"), section.body)
            more.clicked.connect(self._more_album_favorites)
            section.body_layout.addWidget(more)

    def _more_album_favorites(self):
        self._album_favorite_limit += 12
        self._show_album_favorites()

    def _refresh_memory_album_page(self):
        if not self._memory_album_page_ready():
            return
        self._sync_memory_characters(self._memory_album_character_combo)
        character = self._selected_memory_album_character()
        recent = self._memory_album_summary_panel
        self._memory_album_character_combo.setVisible(bool(character))
        self._memory_album_download.setVisible(not character)
        for section in (self._memory_album_favorites_panel, self._memory_album_chain_panel, self._memory_album_timeline_panel):
            section.setVisible(bool(character))
        if not character:
            recent.setSummary("")
            self._memory_album_summary_label.setText(_tr("SettingsWindow.memory_album_missing"))
            return
        db = self._memory_database()
        user_key = user_key_from_config(self._cfg)
        user_display = self._memory_user_display(user_key) or display_user_name(user_key)
        recent.setSummary(_readable(_tr("SettingsWindow.memory_current_user", display=user_display)))
        character_name = self._model_manager.get_display_name(character)
        aliases = self._memory_album_character_aliases(character)
        messages = db.get_character_recent_messages(character, user_key, limit=28, character_aliases=aliases)
        favorites = db.get_character_memories_by_kind(character, user_key, "favorite", limit=80)
        chain = db.get_character_conversation_chain(character, user_key, limit=18, character_aliases=aliases)
        days = db.get_character_album_days(character, user_key, limit=30, character_aliases=aliases)
        self._memory_album_summary_label.setText(_readable(
            self._album_summary_text(character, messages, favorites, user_display)
        ))
        if getattr(self, "_album_scope", None) != (character, user_key):
            self._album_favorite_limit = 12
        self._album_scope = (character, user_key)
        self._album_favorites = favorites
        self._memory_album_favorites_panel.setSummary(
            _tr("SettingsWindow.memory_album_summary_favorites", count=len(favorites))
        )
        self._show_album_favorites()

        conversations = self._memory_album_chain_panel
        self._clear_album_layout(conversations.body_layout)
        conversations.setSummary(_tr("SettingsWindow.memory_album_conversations", count=len(chain)))
        if not chain:
            conversations.body_layout.addWidget(setting_hint(_tr("SettingsWindow.memory_album_no_chain"), conversations.body))
        for index, item in enumerate(chain, start=1):
            source = _tr("SettingsWindow.memory_album_group_source", default="群聊", members=character_name) if item.get("source") == "group" else _tr("SettingsWindow.memory_album_private_source", default="私聊")
            last_at = item.get("last_message_at") or item.get("created_at") or ""
            date, time = self._album_date_time(last_at)
            preview = self._album_clean_content(item.get("preview") or item.get("title") or item.get("first_user", ""))
            if not preview:
                preview = _tr("SettingsWindow.memory_album_recent_no_topic", default="无话题")
            title = _tr(
                "SettingsWindow.memory_album_chain_row",
                default="{time} · {preview}",
                time=time or date or str(index),
                preview=preview,
                index=index,
            )
            meta = _tr(
                "SettingsWindow.memory_album_chain_meta",
                default="{source} · {count} 条 · {time}",
                date=date,
                source=source,
                count=int(item.get("message_count") or 0),
                time=last_at,
            )
            first_user = self._album_clean_content(item.get("first_user", ""))
            body = f"{user_display or _tr('ChatWindow.you', default='你')}：{self._album_trim(first_user, 150)}" if first_user else ""
            self._album_add_row(conversations, title, meta, body)

        timeline = self._memory_album_timeline_panel
        self._clear_album_layout(timeline.body_layout)
        if not days:
            timeline.setSummary(_tr("SettingsWindow.memory_album_no_timeline"))
            timeline.body_layout.addWidget(setting_hint(_tr("SettingsWindow.memory_album_no_recent"), timeline.body))
        else:
            first, last = days[-1].get("day", ""), days[0].get("day", "")
            timeline.setSummary(first if first == last else f"{first} – {last}")
        for item in days:
            memory_count = int(item.get("memory_count") or 0)
            favorite_count = int(item.get("favorite_count") or 0)
            meta = _tr(
                "SettingsWindow.memory_album_day_meta",
                default="{count} 条消息 · {memories} 条记忆 · {favorites} 句收藏",
                date=item.get("day", ""),
                count=int(item.get("message_count") or 0),
                memories=memory_count,
                favorites=favorite_count,
            )
            snippet_items = item.get("snippet_items") or []
            lines = []
            for snippet in snippet_items[:3]:
                if not isinstance(snippet, dict):
                    continue
                lines.append(self._album_message_line(snippet, user_display, character_name, 96))
            if not lines:
                snippets = [self._album_clean_content(text) for text in item.get("snippets", []) if text]
                lines = [self._album_trim(text, 96) for text in snippets[:3]]
            body = "\n".join(lines)
            self._album_add_row(timeline, item.get("day", ""), meta, body)
