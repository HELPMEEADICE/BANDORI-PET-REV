import html
import sqlite3
import uuid
from dataclasses import dataclass

from bandori_core.data_package import import_fields, public_profiles, validate_relationship_numbers
from settings_window.constants import *
from settings_window.widgets import *
from settings_window.workers import *
from bandori_core.proactive_care_policy import editable_care_policy
from bandori_platform.screen_awareness_config import SCREEN_RECEIVER_KEYS
from settings_window.pages.screen_awareness import SCREEN_COMMIT_KEYS, clamp_screen_awareness_interval


@dataclass
class _DataImport:
    patch: dict
    sections: set
    relationship: dict | None
    operation: str = ""
    notice: QWidget | None = None


class DataManagementPageMixin:

    def _data_management_categories(self) -> list[tuple[str, str, str]]:
        return [
            (
                DATA_CATEGORY_LIVE2D,
                _tr("SettingsWindow.data_category_live2d", default="Live2D 角色/服装/动作"),
                _tr("SettingsWindow.data_category_live2d_desc", default="当前台前展示的全部角色、服装和自定义动作。"),
            ),
            (
                DATA_CATEGORY_CLICK_PROFILES,
                _tr("SettingsWindow.data_category_click_profiles", default="点击动作反馈预设"),
                _tr("SettingsWindow.data_category_click_profiles_desc", default="已保存的点击动作反馈自定义预设档案，不包含系统内置原版预设。"),
            ),
            (
                DATA_CATEGORY_LLM,
                _tr("SettingsWindow.data_category_llm", default="LLM 配置"),
                _tr("SettingsWindow.data_category_llm_desc", default="自定义 LLM 内容；不包含内置预设和 API 密钥。"),
            ),
            (
                DATA_CATEGORY_TTS,
                _tr("SettingsWindow.data_category_tts", default="TTS 配置"),
                _tr("SettingsWindow.data_category_tts_desc", default="TTS 开关、接口、语言、参考音色和生成参数。"),
            ),
            (
                DATA_CATEGORY_ASR,
                _tr("SettingsWindow.data_category_asr", default="ASR 语音输入配置"),
                _tr("SettingsWindow.data_category_asr_desc", default="语音识别开关、接口、模型、语言和输入行为。"),
            ),
            (
                DATA_CATEGORY_POV,
                _tr("SettingsWindow.data_category_pov", default="POV 配置"),
                _tr("SettingsWindow.data_category_pov_desc", default="POV 模式、自定义提示词、角色扮演对象和保存的人设。"),
            ),
            (
                DATA_CATEGORY_CHARACTER_PERSONA,
                _tr("SettingsWindow.data_category_character_persona", default="角色人格"),
                _tr("SettingsWindow.data_category_character_persona_desc", default="每个角色的自定义人格文档预设和当前启用项。"),
            ),
            (
                DATA_CATEGORY_RELATIONSHIP,
                _tr("SettingsWindow.data_category_relationship", default="好感度与记忆"),
                _tr("SettingsWindow.data_category_relationship_desc", default="角色关系状态和长期记忆。"),
            ),
            (
                DATA_CATEGORY_REMINDERS,
                _tr("SettingsWindow.data_category_reminders", default="闹钟 / 番茄钟"),
                _tr("SettingsWindow.data_category_reminders_desc", default="闹钟、番茄钟和提醒展示方式。"),
            ),
            (
                DATA_CATEGORY_COMPACT,
                _tr("SettingsWindow.data_category_compact", default="悬浮窗配置"),
                _tr("SettingsWindow.data_category_compact_desc", default="悬浮窗、状态端口、颜色、透明度和字体。"),
            ),
            (
                DATA_CATEGORY_CHAT,
                _tr("SettingsWindow.data_category_chat", default="聊天接入配置"),
                _tr("SettingsWindow.data_category_chat_desc", default="外部聊天接入端口、上下文和 Token。"),
            ),
            (
                DATA_CATEGORY_MCP,
                _tr("SettingsWindow.data_category_mcp", default="MCP / Computer Use"),
                _tr("SettingsWindow.data_category_mcp_desc", default="MCP 服务器和电脑控制权限。"),
            ),
            (
                DATA_CATEGORY_MISC,
                _tr("SettingsWindow.data_category_misc", default="画质与杂项"),
                _tr("SettingsWindow.data_category_misc_desc", default="画质、刷新率、垂直同步、置顶兼容、自启动、不透明度、主题和语言等。"),
            ),
            (
                DATA_CATEGORY_ALL,
                _tr("SettingsWindow.data_category_all", default="全部迁移配置"),
                _tr("SettingsWindow.data_category_all_desc", default="导出以上全部内容，用于迁移到另一份 BandoriPet。"),
            ),
        ]


    def _build_data_management_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("dataManagementPage")
        page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        title = TitleLabel(_tr("SettingsWindow.data_management_title", default="数据管理"), page)
        layout.addWidget(title)
        subtitle = _wrap_label(SubtitleLabel(_tr(
            "SettingsWindow.data_management_subtitle",
            default="按类别导入或导出设置配置；全部迁移配置会把可迁移内容打包到一个 JSON 文件里。",
        ), page))
        layout.addWidget(subtitle)

        select_row = QHBoxLayout()
        select_row.setContentsMargins(0, 0, 0, 0)
        select_row.setSpacing(10)
        select_row.addWidget(BodyLabel(_tr("SettingsWindow.data_management_category", default="配置类别"), page))
        self._data_category_combo = OpaqueDropDownComboBox(page)
        self._data_category_combo.setFixedHeight(36)
        for key, label, _desc in self._data_management_categories():
            self._data_category_combo.addItem(label, userData=key)
        self._data_category_combo.currentIndexChanged.connect(self._update_data_management_hints)
        select_row.addWidget(self._data_category_combo, 1)
        layout.addLayout(select_row)

        self._data_category_detail = _wrap_label(BodyLabel("", page))
        layout.addWidget(self._data_category_detail)
        self._data_section_hint = _wrap_label(BodyLabel("", page))
        layout.addWidget(self._data_section_hint)
        self._data_security_hint = _wrap_label(BodyLabel(_tr(
            "SettingsWindow.data_note_llm_keys",
            default="LLM API 密钥不会导出，也不会被导入覆盖。",
        ), page))
        layout.addWidget(self._data_security_hint)
        self._data_merge_hint = _wrap_label(BodyLabel(_tr(
            "SettingsWindow.data_note_relationship",
            default="好感度与记忆会合并写入本地数据库。",
        ), page))
        layout.addWidget(self._data_merge_hint)
        self._data_hint_labels = [
            self._data_category_detail,
            self._data_section_hint,
            self._data_security_hint,
            self._data_merge_hint,
        ]

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        self._data_export_btn = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.data_export", default="导出配置"), page)
        self._data_export_btn.setFixedHeight(36)
        self._data_export_btn.clicked.connect(self._on_export_data_package_clicked)
        self._data_import_btn = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.data_import", default="导入配置"), page)
        self._data_import_btn.setFixedHeight(36)
        self._data_import_btn.clicked.connect(self._on_import_data_package_clicked)
        action_row.addWidget(self._data_export_btn)
        action_row.addWidget(self._data_import_btn)
        action_row.addStretch()
        layout.addLayout(action_row)

        chat_title = SubtitleLabel(_tr("SettingsWindow.chat_data_title"), page)
        layout.addWidget(chat_title)
        layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.chat_data_hint"), page)))

        chat_action_row = QHBoxLayout()
        chat_action_row.setContentsMargins(0, 0, 0, 0)
        chat_action_row.setSpacing(8)
        self._chat_export_btn = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.chat_data_export"), page)
        self._chat_export_btn.setFixedHeight(36)
        self._chat_export_btn.clicked.connect(self._on_export_chat_database_clicked)
        self._chat_import_btn = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.chat_data_import"), page)
        self._chat_import_btn.setFixedHeight(36)
        self._chat_import_btn.clicked.connect(self._on_import_chat_database_clicked)
        chat_action_row.addWidget(self._chat_export_btn)
        chat_action_row.addWidget(self._chat_import_btn)
        chat_action_row.addStretch()
        layout.addLayout(chat_action_row)

        attachment_title = SubtitleLabel(
            _tr("SettingsWindow.attachment_files_title", default="聊天文件管理"),
            page,
        )
        layout.addWidget(attachment_title)
        attachment_hint = _wrap_label(BodyLabel(_tr(
            "SettingsWindow.attachment_files_hint",
            default="管理聊天中上传的图片和文件。清理后，历史消息中的对应附件将无法再次查看。",
        ), page))
        layout.addWidget(attachment_hint)

        attachment_stats_row = QHBoxLayout()
        attachment_stats_row.setContentsMargins(0, 0, 0, 0)
        attachment_stats_row.setSpacing(8)
        self._attachment_files_stats = BodyLabel("", page)
        attachment_stats_row.addWidget(self._attachment_files_stats, 1)
        self._attachment_files_refresh_btn = PushButton(
            FluentIcon.SYNC,
            _tr("SettingsWindow.attachment_files_refresh", default="刷新"),
            page,
        )
        self._attachment_files_refresh_btn.setFixedHeight(36)
        self._attachment_files_refresh_btn.clicked.connect(self._refresh_attachment_file_stats)
        attachment_stats_row.addWidget(self._attachment_files_refresh_btn)
        self._attachment_files_clear_btn = PushButton(
            FluentIcon.DELETE,
            _tr("SettingsWindow.attachment_files_clear", default="清除全部文件"),
            page,
        )
        self._attachment_files_clear_btn.setFixedHeight(36)
        self._attachment_files_clear_btn.clicked.connect(self._clear_chat_attachment_files)
        attachment_stats_row.addWidget(self._attachment_files_clear_btn)
        layout.addLayout(attachment_stats_row)

        attachment_retention_row = QHBoxLayout()
        attachment_retention_row.setContentsMargins(0, 0, 0, 0)
        attachment_retention_row.setSpacing(8)
        attachment_retention_row.addWidget(BodyLabel(
            _tr("SettingsWindow.attachment_files_cleanup_mode", default="文件清理方式"),
            page,
        ))
        self._attachment_cleanup_mode = OpaqueDropDownComboBox(page)
        self._attachment_cleanup_mode.addItem(
            _tr("SettingsWindow.attachment_files_cleanup_manual", default="仅手动清理"),
            userData="manual",
        )
        self._attachment_cleanup_mode.addItem(
            _tr("SettingsWindow.attachment_files_cleanup_auto", default="自动清理"),
            userData="auto",
        )
        self._attachment_cleanup_mode.setMinimumWidth(140)
        attachment_retention_row.addWidget(self._attachment_cleanup_mode)
        self._attachment_retention_days = SpinBox(page)
        self._attachment_retention_days.setRange(1, 3650)
        self._attachment_retention_days.setFixedWidth(120)
        attachment_retention_row.addWidget(self._attachment_retention_days)
        attachment_retention_row.addWidget(BodyLabel(
            _tr("SettingsWindow.attachment_files_days", default="天"),
            page,
        ))
        attachment_retention_row.addStretch()
        layout.addLayout(attachment_retention_row)

        self._attachment_cleanup_mode.currentIndexChanged.connect(
            self._on_attachment_retention_changed
        )
        self._attachment_retention_days.editingFinished.connect(
            self._on_attachment_retention_changed
        )
        self._load_attachment_file_settings()
        self._refresh_attachment_file_stats()

        layout.addStretch()

        self._update_data_management_hints()
        self._style_data_management_page(page)
        self._connect_theme_changed(lambda: self._style_data_management_page(page))
        return page


    @staticmethod
    def _format_attachment_file_size(size: int) -> str:
        value = max(0, int(size or 0))
        units = ("B", "KB", "MB", "GB", "TB")
        amount = float(value)
        for unit in units:
            if amount < 1024 or unit == units[-1]:
                if unit == "B":
                    return f"{int(amount)} {unit}"
                return f"{amount:.1f} {unit}"
            amount /= 1024
        return f"{value} B"


    def _load_attachment_file_settings(self):
        if not self._cfg or not hasattr(self, "_attachment_cleanup_mode"):
            return
        from bandori_chat.chat_attachment_manager import clamp_attachment_retention_days

        mode = "auto" if bool(
            self._cfg.get("chat_attachment_auto_cleanup_enabled", False)
        ) else "manual"
        self._attachment_cleanup_mode.blockSignals(True)
        for index in range(self._attachment_cleanup_mode.count()):
            if self._attachment_cleanup_mode.itemData(index) == mode:
                self._attachment_cleanup_mode.setCurrentIndex(index)
                break
        self._attachment_cleanup_mode.blockSignals(False)
        self._attachment_retention_days.blockSignals(True)
        self._attachment_retention_days.setValue(clamp_attachment_retention_days(
            self._cfg.get("chat_attachment_retention_days", 30)
        ))
        self._attachment_retention_days.blockSignals(False)
        self._attachment_retention_days.setEnabled(mode == "auto")


    def _on_attachment_retention_changed(self, *_args):
        if not self._cfg or not hasattr(self, "_attachment_cleanup_mode"):
            return
        from bandori_chat.chat_attachment_manager import (
            clamp_attachment_retention_days,
            cleanup_chat_attachments,
        )

        mode = self._attachment_cleanup_mode.itemData(
            self._attachment_cleanup_mode.currentIndex()
        ) or "manual"
        days = clamp_attachment_retention_days(self._attachment_retention_days.value())
        enabled = mode == "auto"
        self._attachment_retention_days.setEnabled(enabled)
        self._cfg.set("chat_attachment_auto_cleanup_enabled", enabled)
        self._cfg.set("chat_attachment_retention_days", days)
        try:
            _require_config_saved(self._cfg)
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.attachment_settings_save_failed_title", default="保存失败"),
                str(exc),
                duration=3500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False
        self.settings_changed.emit({
            "chat_attachment_auto_cleanup_enabled": enabled,
            "chat_attachment_retention_days": days,
        })
        if enabled:
            cleanup_chat_attachments(days)
            self._refresh_attachment_file_stats()
        return True


    def _refresh_attachment_file_stats(self):
        if not hasattr(self, "_attachment_files_stats"):
            return
        from bandori_chat.chat_attachment_manager import get_chat_attachment_stats

        stats = get_chat_attachment_stats()
        self._attachment_files_stats.setText(_tr(
            "SettingsWindow.attachment_files_stats",
            default="已保存 {count} 个文件，共 {size}",
            count=stats["file_count"],
            size=self._format_attachment_file_size(stats["total_bytes"]),
        ))
        self._attachment_files_clear_btn.setEnabled(stats["file_count"] > 0)


    def _clear_chat_attachment_files(self):
        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.attachment_files_clear_confirm_title", default="清除聊天文件"),
            _tr(
                "SettingsWindow.attachment_files_clear_confirm_content",
                default="确定要删除聊天中上传的全部图片和文件吗？历史消息中的附件将无法恢复。",
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            from bandori_chat.chat_attachment_manager import cleanup_chat_attachments

            result = cleanup_chat_attachments()
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.attachment_files_clear_failed_title", default="清理失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        self._refresh_attachment_file_stats()
        InfoBar.success(
            _tr("SettingsWindow.attachment_files_clear_success_title", default="清理完成"),
            _tr(
                "SettingsWindow.attachment_files_clear_success_content",
                default="已删除 {count} 个文件，释放 {size}。",
                count=result["deleted_files"],
                size=self._format_attachment_file_size(result["deleted_bytes"]),
            ),
            duration=3000,
            position=InfoBarPosition.TOP,
            parent=self,
        )


    def _on_export_data_package_clicked(self):
        self._run_data_management_action(
            self._export_data_package,
            _tr("SettingsWindow.data_export_failed_title", default="导出失败"),
        )


    def _on_import_data_package_clicked(self):
        self._run_data_management_action(
            self._import_data_package,
            _tr("SettingsWindow.data_import_failed_title", default="导入失败"),
        )


    def _on_export_chat_database_clicked(self):
        self._run_data_management_action(
            self._export_chat_database,
            _tr("SettingsWindow.chat_data_failed_title", default="聊天数据操作失败"),
        )


    def _on_import_chat_database_clicked(self):
        self._run_data_management_action(
            self._import_chat_database,
            _tr("SettingsWindow.chat_data_failed_title", default="聊天数据操作失败"),
        )


    def _run_data_management_action(self, action, title: str):
        try:
            action()
        except Exception as exc:
            InfoBar.error(
                title,
                str(exc),
                duration=4500,
                position=InfoBarPosition.TOP,
                parent=self,
            )


    @staticmethod
    def _data_file_dialog_options():
        return QFileDialog.Option.DontUseNativeDialog


    def _get_data_save_file_name(self, caption: str, directory: str, file_filter: str):
        try:
            return QFileDialog.getSaveFileName(
                self,
                caption,
                directory,
                file_filter,
                options=self._data_file_dialog_options(),
            )
        except TypeError:
            return QFileDialog.getSaveFileName(self, caption, directory, file_filter)


    def _get_data_open_file_name(self, caption: str, directory: str, file_filter: str):
        try:
            return QFileDialog.getOpenFileName(
                self,
                caption,
                directory,
                file_filter,
                options=self._data_file_dialog_options(),
            )
        except TypeError:
            return QFileDialog.getOpenFileName(self, caption, directory, file_filter)


    def _style_data_management_page(self, page: QWidget):
        dark = isDarkTheme()
        page_bg = _BG_DARK if dark else _BG_LIGHT
        muted = "#a0a7b7" if dark else "#6b7280"
        page.setStyleSheet(f"""
            QWidget#dataManagementPage {{
                background: {page_bg};
            }}
            BodyLabel[dataManagementHint="true"] {{
                color: {muted};
                font-size: 13px;
            }}
        """)
        for label in getattr(self, "_data_hint_labels", []):
            label.setProperty("dataManagementHint", True)
            label.style().unpolish(label)
            label.style().polish(label)
        self._refresh_theme_widget_styles(page)


    def _selected_data_category(self) -> str:
        if not hasattr(self, "_data_category_combo"):
            return DATA_CATEGORY_ALL
        return self._data_category_combo.itemData(self._data_category_combo.currentIndex()) or DATA_CATEGORY_ALL


    def _data_category_label(self, category: str) -> str:
        if category == DATA_CATEGORY_SCREEN_AWARENESS:
            return _tr("SettingsWindow.nav_screen_awareness", default="屏幕感知")
        for key, label, _desc in self._data_management_categories():
            if key == category:
                return label
        return category


    def _update_data_management_hints(self, *_args):
        if not hasattr(self, "_data_category_detail"):
            return
        category = self._selected_data_category()
        for key, _label, desc in self._data_management_categories():
            if key == category:
                self._data_category_detail.setText(desc)
                break
        sections = self._data_sections_for_category(category)
        section_names = " / ".join(self._data_category_label(section) for section in sections)
        self._data_section_hint.setText(_tr(
            "SettingsWindow.data_sections_hint",
            default="将处理：{sections}。屏幕感知和模型接收方只导出已保存值。",
            sections=section_names,
        ))


    def _data_sections_for_category(self, category: str) -> list[str]:
        if category == DATA_CATEGORY_ALL:
            return list(DATA_EXPORT_ORDER)
        return [category]


    def _default_data_package_path(self, category: str) -> str:
        safe_category = category if category != DATA_CATEGORY_ALL else "all"
        filename = f"bandori-settings-{safe_category}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        return str(app_base_dir() / filename)


    def _sync_loaded_config_pages_for_data_export(self):
        if not self._cfg:
            return
        protected = SCREEN_COMMIT_KEYS | {"llm_api_key", "llm_aux_api_key", "llm_active_api_profile"}
        self._cfg.adopt_committed(self._cfg.saved_values(protected, first_run_defaults=True))
        if self._configured_models and not self._save_configured_models(show_error=False):
            _raise_config_save_failed()
        if self._llm_config_widgets_ready():
            if not self._save_llm_config(show_info=False, include_receiver=False):
                _raise_config_save_failed()
        if self._tts_config_widgets_ready():
            self._save_tts_config(show_info=False)
        if self._asr_config_widgets_ready():
            self._save_asr_config(show_info=False)
        if self._compact_config_widgets_ready():
            self._save_compact_window_config(show_info=False, emit_update=False)
        if self._chat_integration_widgets_ready():
            self._save_chat_integration_config(show_info=False, emit_update=False)
        if self._mcp_computer_widgets_ready():
            self._save_mcp_computer_config(show_info=False)
        if hasattr(self, "_reminder_display_mode"):
            self._save_reminder_config(show_info=False, emit_update=False)
        if hasattr(self, "_opacity_slider"):
            self._cfg.set("fps", self._current_fps_setting())
            self._cfg.set("show_fps", self._current_show_fps_setting())
            self._cfg.set("opacity", self._opacity_slider.value() / 100.0)
            self._cfg.set("dark_theme", self._theme_combo.currentData())
            self._cfg.set("vsync", self._current_vsync_setting())
            self._cfg.set("gpu_acceleration", self._current_gpu_acceleration_setting())
            self._cfg.set("music_bounce_enabled", self._current_music_bounce_setting())
            self._cfg.set("game_topmost", self._game_topmost_switch.isChecked())
            self._cfg.set(
                "obs_window_capture_compatible",
                self._obs_window_capture_compatible_switch.isChecked(),
            )
            self._cfg.set("chat_window_normal_window", self._chat_window_normal_window_switch.isChecked())
            self._cfg.set("hide_live2d_model", self._hide_live2d_model_switch.isChecked())
            self._cfg.set("auto_start", self._auto_start_supported and self._auto_start_switch.isChecked())
            self._cfg.set("live2d_quality", self._live2d_quality)
            self._cfg.set("live2d_scale", self._live2d_scale)
            self._cfg.set("moc_legacy_framing_enabled", self._moc_legacy_framing_enabled)
            self._cfg.set("moc3_leg_crop_enabled", self._moc3_leg_crop_enabled)
            self._cfg.set("moc3_visible_height", self._moc3_visible_height)
            _require_config_saved(self._cfg)


    def _package_result(self, show, title, content, duration):
        # The Fluent timeout uses a contextless Python slot in showEvent. Bind
        # dismissal to this bar so closing the page also cancels the callback.
        bar = show(title, content, duration=-1, position=InfoBarPosition.TOP, parent=self)
        QTimer.singleShot(duration, bar, bar.close)

    def _export_data_package(self):
        if not self._cfg:
            return
        category = self._selected_data_category()
        try:
            self._sync_loaded_config_pages_for_data_export()
            payload = self._build_data_package(category)
        except Exception as exc:
            self._package_result(InfoBar.error, _tr("SettingsWindow.data_export_failed_title"), str(exc), 4000)
            return
        path, _selected_filter = self._get_data_save_file_name(
            _tr("SettingsWindow.data_export_dialog", default="导出设置配置"),
            self._default_data_package_path(category),
            _tr("SettingsWindow.data_package_filter", default="BandoriPet 设置配置 (*.json)"),
        )
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".json"
        try:
            parent_dir = os.path.dirname(os.path.abspath(path))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except (OSError, TypeError, ValueError) as exc:
            self._package_result(InfoBar.error, _tr("SettingsWindow.data_export_failed_title"), str(exc), 4000)
            return
        self._package_result(InfoBar.success, _tr("SettingsWindow.data_export_success_title"),
                             _tr("SettingsWindow.data_export_success_content", count=len(payload["sections"])), 2600)


    def _import_data_package(self):
        if not self._cfg:
            return
        category = self._selected_data_category()
        path, _selected_filter = self._get_data_open_file_name(
            _tr("SettingsWindow.data_import_dialog", default="导入设置配置"),
            str(app_base_dir()),
            _tr("SettingsWindow.data_package_filter", default="BandoriPet 设置配置 (*.json)"),
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            sections = self._extract_data_package_sections(payload, category)
            job = self._prepare_data_import(sections)
        except (OSError, ValueError) as exc:
            self._package_result(InfoBar.error, _tr("SettingsWindow.data_import_failed_title"), str(exc), 4500)
            return
        if not job.sections:
            self._package_result(InfoBar.warning, _tr("SettingsWindow.data_import_empty_title"),
                                 _tr("SettingsWindow.data_import_empty_content"), 2800)
            return
        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.data_import_confirm_title", default="确认导入配置"),
            _tr(
                "SettingsWindow.data_import_confirm_content",
                default="将导入“{category}”中的 {count} 个配置分组，并覆盖对应本地设置。是否继续？",
                category=self._data_category_label(category),
                count=len(job.sections),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if not self._confirm_import_receivers(job.patch):
            return
        self._start_data_import(job)

    def _confirm_import_receivers(self, patch):
        # Check every imported destination, including inactive profiles. An
        # empty auxiliary key can inherit the primary key at request time.
        fields = ("llm_api_url", "llm_aux_api_url", "asr_api_url", "napcat_ws_url", "tts_api_url")
        receivers = {}
        for source in (patch, *patch.get("llm_api_profiles", [])):
            for key in fields:
                url = str(source.get(key) or "").strip()
                if url:
                    receivers.setdefault(url, set()).add(key)
        if patch.get("screen_awareness_enabled") or "screen_awareness_model_mode" in patch or (
            "llm_aux_api_url" in patch and not patch["llm_aux_api_url"].strip()
        ):
            for key in fields[:2]:
                url = str(patch.get(key, self._cfg.get(key)) or "").strip()
                if url:
                    receivers.setdefault(url, set()).add(key)
        if not receivers and not patch.get("screen_awareness_enabled"):
            return True
        # Escape untrusted rich text and make invisible/bidi characters visible.
        lines = [f"{', '.join(sorted(keys))} — {html.escape(ascii(url))}" for url, keys in receivers.items()]
        message = html.escape(_tr("SettingsWindow.data_import_receivers"))
        reply = QMessageBox.warning(
            self, _tr("SettingsWindow.data_import_confirm_title"),
            "<p>" + message + "</p>" + "<br>".join(lines),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _prepare_data_import(self, sections):
        patch, selected, relationship = {}, set(), None
        for section, content in sections.items():
            if section == DATA_CATEGORY_RELATIONSHIP:
                relationship = content.get("relationship")
                if not isinstance(relationship, dict) or any(
                    not isinstance(relationship.get(key, []), list)
                    for key in ("relationship_states", "character_memories")
                ):
                    raise ValueError(_tr("SettingsWindow.data_import_invalid"))
                validate_relationship_numbers(relationship)
                selected.add(section)
                continue
            values = content.get("config")
            if not isinstance(values, dict):
                raise ValueError(_tr("SettingsWindow.data_import_invalid"))
            try:
                fields = import_fields(values, DATA_CONFIG_KEYS.get(section, ()))
            except ValueError as exc:
                raise ValueError(f"{_tr('SettingsWindow.data_import_invalid')} ({exc})") from exc
            if fields:
                patch.update(fields)
                selected.add(section)
        policy_key = PROACTIVE_CARE_POLICY_CONFIG_KEY
        interval_key = "screen_awareness_interval_minutes"
        if policy_key in patch or interval_key in patch:
            imported = patch.get(policy_key)
            policy = editable_care_policy(imported if isinstance(imported, dict) else self._cfg.get(policy_key))
            if interval_key in patch and not (isinstance(imported, dict) and "global_cooldown_minutes" in imported):
                policy["global_cooldown_minutes"] = clamp_screen_awareness_interval(patch[interval_key])
            patch[policy_key], patch[interval_key] = policy, policy["global_cooldown_minutes"]

        return _DataImport(patch, selected, relationship)

    def _start_data_import(self, job):
        active = getattr(self, "_data_import", None)
        if active and active.operation:
            # A superseded confirmation has no authority over this page or its DB.
            self._screen_submissions.pop(active.operation, None)
        if active and active.notice and isValid(active.notice):
            active.notice.close()
        self._data_import = job
        if not job.patch:
            self._import_relationship(job)
            return
        job.operation = f"import:{time.perf_counter_ns()}:{uuid.uuid4().hex}"

        def close_notice():
            job.operation = ""
            if job.notice and isValid(job.notice):
                job.notice.close()
                job.notice = None

        def refused(reason):
            close_notice()
            message = "ScreenRound.save_failed" if reason == "save_failed" else "SettingsWindow.data_import_rejected"
            self._import_notice(job, _tr(message), lambda: self._start_data_import(job))

        def accepted(keys):
            close_notice()
            try:
                saved = self._cfg.saved_values(keys)
            except (OSError, ValueError) as exc:
                self._import_notice(job, _tr("SettingsWindow.data_import_reload") + "\n" + str(exc),
                                    lambda: accepted(keys))
                return
            self._cfg.adopt_committed(saved)
            self._refresh_after_data_import(job)
            self._import_relationship(job)

        def query():
            send = getattr(self, "_ipc_output", None)
            if send:
                send("SCREEN_SETTINGS_QUERY\t" + job.operation)

        self._request_screen_save(job.patch, import_op=job.operation, after=accepted, failed=refused,
                                  unknown=lambda: self._import_notice(
                                      job, _tr("SettingsWindow.data_import_unknown"), query, query_only=True))

    def _import_notice(self, job, message, retry, *, query_only=False):
        bar = InfoBar.error(_tr("SettingsWindow.data_import_failed_title") if not query_only else
                            _tr("SettingsWindow.data_import"), message,
                            duration=-1, position=InfoBarPosition.TOP, parent=self)
        job.notice = bar
        button = PushButton(_tr("SettingsWindow.data_import_query" if query_only else "SettingsWindow.data_import_retry"), bar)
        def clicked():
            if self._data_import is not job or job.notice is not bar:
                return
            if not query_only:
                job.notice = None
                bar.close()
            retry()
        button.clicked.connect(clicked)
        bar.addWidget(button)

    def _import_relationship(self, job):
        if job.relationship is not None:
            from bandori_core.database_manager import import_relationship_data
            try:
                import_relationship_data(job.relationship)
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                message = _tr("SettingsWindow.data_import_partial") + "\n" if job.patch else ""
                self._import_notice(job, message + str(exc), lambda: self._import_relationship(job))
                return
            self._reset_cached_database_managers()
            if self._memory_page_ready():
                self._refresh_memory_page()
        self._data_import = None
        self._package_result(InfoBar.success, _tr("SettingsWindow.data_import_success_title"),
                             _tr("SettingsWindow.data_import_success_content", count=len(job.sections)), 3000)


    def _build_data_package(self, category: str) -> dict:
        sections = {}
        for section in self._data_sections_for_category(category):
            if section == DATA_CATEGORY_RELATIONSHIP:
                from bandori_core.database_manager import export_relationship_data
                sections[section] = {
                    "relationship": export_relationship_data(),
                }
                continue
            keys = DATA_CONFIG_KEYS.get(section, ())
            data = self._config_values_for_data_section(section, keys)
            sections[section] = {"config": data}
        return {
            "format": DATA_PACKAGE_FORMAT,
            "version": DATA_PACKAGE_VERSION,
            "app_version": APP_VERSION,
            "category": category,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "sections": sections,
        }


    def _config_values_for_data_section(self, section: str, keys) -> dict:
        data = {}
        for key in keys:
            value = self._cfg.get(key, None)
            if key in SECRET_CONFIG_KEYS:
                continue
            if section == DATA_CATEGORY_LLM and key == "llm_api_profiles":
                data[key] = public_profiles(value)
                continue
            if section == DATA_CATEGORY_LLM and key == "llm_active_api_profile":
                active = str(value or "").strip()
                data[key] = "" if active in BUILTIN_LLM_API_PROFILE_NAMES else active
                continue
            if section == DATA_CATEGORY_CLICK_PROFILES and key == "click_motion_profiles":
                data[key] = self._sanitized_click_motion_profiles(value)
                continue
            data[key] = value
        return data


    def _sanitized_click_motion_profiles(self, profiles) -> list[dict]:
        from bandori_live2d.click_motion_presets import BUILTIN_PROFILE_NAMES

        if not isinstance(profiles, list):
            return []
        result = []
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            name = str(profile.get("name", "")).strip()
            if not name or name in BUILTIN_PROFILE_NAMES:
                continue
            result.append(profile)
        return result


    def _extract_data_package_sections(self, payload, selected_category: str) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("settings package must be a JSON object")
        if payload.get("format") != DATA_PACKAGE_FORMAT:
            raise ValueError("unsupported settings package format")
        sections = payload.get("sections", {})
        if not isinstance(sections, dict):
            raise ValueError("settings package sections must be a JSON object")
        if selected_category == DATA_CATEGORY_ALL:
            return {
                key: value
                for key, value in sections.items()
                if key in DATA_EXPORT_ORDER and isinstance(value, dict)
            }
        section = sections.get(selected_category)
        return {selected_category: section} if isinstance(section, dict) else {}


    def _reset_cached_database_managers(self):
        for attr in ("_memory_db", "_stats_db", "_history_db"):
            db = getattr(self, attr, None)
            if db is None:
                continue
            try:
                db.close()
            except Exception:
                pass
            setattr(self, attr, None)


    def _refresh_imported_display(self):
        self._configured_models = self._load_configured_models()
        self._current_char = self._cfg.get("character", self._current_char) if self._cfg else self._current_char
        self._current_costume = self._cfg.get("costume", self._current_costume) if self._cfg else self._current_costume
        if self._configured_models:
            self._selected_list_character = self._current_char or self._configured_models[0]["character"]
        self._live2d_quality = normalize_live2d_quality(self._cfg.get("live2d_quality", "balanced"))
        self._live2d_scale = clamp_live2d_scale(
            self._cfg.get("live2d_scale", 100),
        )
        self._moc_legacy_framing_enabled = bool(
            self._cfg.get("moc_legacy_framing_enabled", False)
        )
        self._moc3_leg_crop_enabled = bool(
            self._cfg.get("moc3_leg_crop_enabled", False)
        )
        self._moc3_visible_height = clamp_moc3_visible_height(
            self._cfg.get("moc3_visible_height", LIVE2D_MOC3_VISIBLE_HEIGHT_MIN)
        )
        self._fps = int(self._cfg.get("fps", self._fps) or self._fps)
        self._opacity = float(self._cfg.get("opacity", self._opacity) or self._opacity)
        self._vsync = bool(self._cfg.get("vsync", self._vsync))
        self._gpu_acceleration = bool(self._cfg.get("gpu_acceleration", self._gpu_acceleration))
        self._game_topmost = bool(self._cfg.get("game_topmost", self._game_topmost))
        self._obs_window_capture_compatible = bool(
            self._cfg.get(
                "obs_window_capture_compatible",
                self._obs_window_capture_compatible,
            )
        )
        self._chat_window_normal_window = bool(
            self._cfg.get("chat_window_normal_window", self._chat_window_normal_window)
        )
        self._hide_live2d_model = bool(self._cfg.get("hide_live2d_model", self._hide_live2d_model))
        self._live2d_idle_actions_enabled = bool(self._cfg.get("live2d_idle_actions_enabled", self._live2d_idle_actions_enabled))
        self._live2d_random_actions_enabled = bool(self._cfg.get("live2d_random_actions_enabled", self._live2d_random_actions_enabled))
        self._live2d_head_tracking_enabled = bool(self._cfg.get("live2d_head_tracking_enabled", self._live2d_head_tracking_enabled))
        self._live2d_mutual_gaze_enabled = bool(self._cfg.get("live2d_mutual_gaze_enabled", self._live2d_mutual_gaze_enabled))
        self._emotion_behavior_enabled = bool(self._cfg.get("emotion_behavior_enabled", self._emotion_behavior_enabled))

        self._refresh_model_list()
        if self._selected_list_character:
            self._show_model_detail()
        self._refresh_side_and_quality_widgets()

    def _refresh_after_data_import(self, job):
        sections = job.sections
        if sections & {DATA_CATEGORY_MISC, DATA_CATEGORY_LIVE2D, DATA_CATEGORY_CLICK_PROFILES}:
            self._refresh_imported_display()
        if sections & {DATA_CATEGORY_LLM, DATA_CATEGORY_POV} and self._llm_config_widgets_ready():
            self._load_llm_config()
        if DATA_CATEGORY_ASR in sections and self._asr_config_widgets_ready():
            self._load_asr_config()
        if DATA_CATEGORY_TTS in sections and self._tts_config_widgets_ready():
            self._load_tts_config()
        if DATA_CATEGORY_COMPACT in sections and self._compact_config_widgets_ready():
            self._load_compact_window_config()
        if DATA_CATEGORY_CHAT in sections and self._chat_integration_widgets_ready():
            self._load_chat_integration_config()
        if DATA_CATEGORY_MCP in sections and self._mcp_computer_widgets_ready():
            self._load_mcp_computer_config()
        if DATA_CATEGORY_REMINDERS in sections and hasattr(self, "_reminder_display_mode"):
            self._load_reminder_config()
        if hasattr(self, "_screen_awareness_enabled"):
            if (SCREEN_COMMIT_KEYS - set(SCREEN_RECEIVER_KEYS)).intersection(job.patch):
                self._load_care_policy_controls()
                self._load_screen_awareness_controls()
            elif set(SCREEN_RECEIVER_KEYS).intersection(job.patch):
                self._update_screen_summary()
        if DATA_CATEGORY_CHARACTER_PERSONA in sections and hasattr(self, "_character_persona_character"):
            self._reload_character_persona_page()
        if "auto_start" in job.patch and hasattr(self, "_auto_start_switch"):
            self._apply_auto_start_setting()
        self._update_data_management_hints()


    def _refresh_side_and_quality_widgets(self):
        if hasattr(self, "_show_fps_switch"):
            self._show_fps_switch.setChecked(bool(self._cfg.get("show_fps", False)))
        if hasattr(self, "_music_bounce_switch"):
            self._music_bounce_switch.setChecked(bool(self._cfg.get("music_bounce_enabled", False)))
        if hasattr(self, "_quality_combo"):
            for index in range(self._quality_combo.count()):
                if self._quality_combo.itemData(index) == self._live2d_quality:
                    self._quality_combo.blockSignals(True)
                    self._quality_combo.setCurrentIndex(index)
                    self._quality_combo.blockSignals(False)
                    break
            self._quality_detail.setText(self._quality_detail_text(self._live2d_quality))
        if hasattr(self, "_live2d_scale_slider"):
            self._live2d_scale_slider.blockSignals(True)
            self._live2d_scale_slider.setValue(self._live2d_scale)
            self._live2d_scale_slider.blockSignals(False)
            self._live2d_scale_input.setText(str(self._live2d_scale))
        if hasattr(self, "_moc_legacy_framing_switch"):
            self._moc_legacy_framing_switch.blockSignals(True)
            self._moc_legacy_framing_switch.setChecked(self._moc_legacy_framing_enabled)
            self._moc_legacy_framing_switch.blockSignals(False)
        if hasattr(self, "_moc3_leg_crop_switch"):
            self._moc3_leg_crop_switch.blockSignals(True)
            self._moc3_leg_crop_switch.setChecked(self._moc3_leg_crop_enabled)
            self._moc3_leg_crop_switch.blockSignals(False)
            self._moc3_visible_height_slider.blockSignals(True)
            self._moc3_visible_height_slider.setValue(self._moc3_visible_height)
            self._moc3_visible_height_slider.blockSignals(False)
            self._moc3_visible_height_input.blockSignals(True)
            self._moc3_visible_height_input.setText(str(self._moc3_visible_height))
            self._moc3_visible_height_input.blockSignals(False)
            self._on_moc3_leg_crop_changed(self._moc3_leg_crop_enabled)
        if hasattr(self, "_fps_slider"):
            self._fps_slider.blockSignals(True)
            self._fps_slider.setValue(max(30, min(240, self._fps)))
            self._fps_slider.blockSignals(False)
            self._fps_value.setText(_tr("SettingsWindow.fps_value", v=self._fps_slider.value()))
            if hasattr(self, "_vsync_switch"):
                self._vsync_switch.blockSignals(True)
                self._vsync_switch.setChecked(self._vsync)
                self._vsync_switch.blockSignals(False)
            self._on_vsync_changed(self._vsync)
        if hasattr(self, "_gpu_acceleration_switch"):
            self._gpu_acceleration_switch.blockSignals(True)
            self._gpu_acceleration_switch.setChecked(self._gpu_acceleration)
            self._gpu_acceleration_switch.blockSignals(False)
        if hasattr(self, "_opacity_slider"):
            self._opacity_slider.setValue(max(20, min(100, int(self._opacity * 100))))
            self._game_topmost_switch.setChecked(self._game_topmost)
            self._obs_window_capture_compatible_switch.setChecked(
                self._obs_window_capture_compatible
            )
            self._chat_window_normal_window_switch.setChecked(self._chat_window_normal_window)
            self._hide_live2d_model_switch.setChecked(self._hide_live2d_model)
            self._auto_start_switch.setChecked(bool(self._cfg.get("auto_start", False)) if self._cfg else False)
            self._sync_live2d_behavior_switches()
            self._opacity_value.setText(_tr("SettingsWindow.opacity_value", v=self._opacity_slider.value()))
        if hasattr(self, "_lang_combo"):
            language = normalize_language(
                str(self._cfg.get("language", "") or current_language())
            ) if self._cfg else current_language()
            for index in range(self._lang_combo.count()):
                if self._lang_combo.itemData(index) == language:
                    self._lang_combo.blockSignals(True)
                    self._lang_combo.setCurrentIndex(index)
                    self._lang_combo.blockSignals(False)
                    break
            if language and language != current_language():
                set_language(language)
        theme_value = self._cfg.get("dark_theme", _THEME_FOLLOW_SYSTEM) if self._cfg else _THEME_FOLLOW_SYSTEM
        apply_app_theme(theme_value)
        if hasattr(self, "_theme_combo"):
            self._theme_combo.blockSignals(True)
            if isinstance(theme_value, bool):
                theme_value = _THEME_ON if theme_value else _THEME_OFF
            idx = self._theme_combo.findData(theme_value)
            if idx >= 0:
                self._theme_combo.setCurrentIndex(idx)
            self._theme_combo.blockSignals(False)


    def _default_chat_backup_path(self) -> str:
        name = "bandori-chat-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".db"
        return str(app_base_dir() / name)


    def _export_chat_database(self):
        path, _selected_filter = self._get_data_save_file_name(
            _tr("SettingsWindow.chat_data_export_dialog"),
            self._default_chat_backup_path(),
            _tr("SettingsWindow.chat_data_filter"),
        )
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".db"

        try:
            from bandori_core.database_manager import export_chat_database

            summary = export_chat_database(path)
            InfoBar.success(
                _tr("SettingsWindow.chat_data_export_title"),
                _tr(
                    "SettingsWindow.chat_data_export_content",
                    conversations=summary["conversations"],
                    messages=summary["messages"],
                    group_messages=summary.get("group_messages", 0),
                ),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        except Exception as exc:
            self._show_chat_data_error(exc)


    def _import_chat_database(self):
        if self._chat_database_import_blocked_by_open_chat():
            return
        path, _selected_filter = self._get_data_open_file_name(
            _tr("SettingsWindow.chat_data_import_dialog"),
            str(app_base_dir()),
            _tr("SettingsWindow.chat_data_filter"),
        )
        if not path:
            return

        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.chat_data_import_confirm_title"),
            _tr("SettingsWindow.chat_data_import_confirm_content"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            from bandori_core.database_manager import import_chat_database

            summary = import_chat_database(path)
            self._reset_cached_database_managers()
            if self._memory_page_ready():
                self._refresh_memory_page()
            if getattr(self, "_statistics_page", None) is not None:
                self._refresh_statistics()
            InfoBar.success(
                _tr("SettingsWindow.chat_data_import_title"),
                _tr(
                    "SettingsWindow.chat_data_import_content",
                    conversations=summary["conversations"],
                    messages=summary["messages"],
                    group_messages=summary.get("group_messages", 0),
                ),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        except Exception as exc:
            self._show_chat_data_error(exc)


    def _chat_database_import_blocked_by_open_chat(self) -> bool:
        try:
            from bandori_chat.chat_runtime import chat_window_is_active

            active = chat_window_is_active()
        except Exception:
            active = False
        if not active:
            return False
        InfoBar.warning(
            _tr("SettingsWindow.chat_data_import_blocked_title", default="请先关闭聊天窗口"),
            _tr(
                "SettingsWindow.chat_data_import_blocked_content",
                default="聊天数据库导入会覆盖当前记录。请先关闭所有聊天窗口，再重新导入。",
            ),
            duration=4500,
            position=InfoBarPosition.TOP,
            parent=self,
        )
        return True


    def _show_chat_data_error(self, exc: Exception):
        InfoBar.error(
            _tr("SettingsWindow.chat_data_failed_title"),
            str(exc),
            duration=4000,
            position=InfoBarPosition.TOP,
            parent=self,
        )


