import secrets

from PySide6.QtWidgets import QButtonGroup

from bandori_core.process_utils import clamp_int
from settings_window.constants import *
from settings_window.setting_cards import SettingsGroup, page_layout, setting_hint
from settings_window.widgets import *
from qfluentwidgets import PasswordLineEdit


def _luminance(color: QColor) -> float:
    """Relative luminance for comparing the text and swatch selection marks."""
    def linear(component):
        return component / 12.92 if component <= 0.04045 else ((component + 0.055) / 1.055) ** 2.4

    return (0.2126 * linear(color.redF()) + 0.7152 * linear(color.greenF())
            + 0.0722 * linear(color.blueF()))


class CompactPageMixin:

    def _build_compact_window_page(self):
        page = self._make_theme_widget(QWidget())
        layout = page_layout(
            page, _tr("SettingsWindow.compact_window_title"),
            _tr("SettingsWindow.compact_window_subtitle"), accent="#3b82f6",
        )
        behavior = SettingsGroup(layout, _tr("SettingsWindow.compact_visibility"), FluentIcon.CHAT)
        self._compact_ai_window_enabled = SwitchButton(behavior.body)
        behavior.add_row(_tr("SettingsWindow.compact_ai_window"), self._compact_ai_window_enabled)

        self._compact_auto_hide_enabled = SwitchButton(behavior.body)
        behavior.add_row(
            _tr("SettingsWindow.compact_auto_hide"), self._compact_auto_hide_enabled,
            _tr("SettingsWindow.compact_auto_hide_hint"),
        )
        self._compact_auto_hide_seconds_input = SpinBox(behavior.body)
        self._compact_auto_hide_seconds_input.setRange(1, 600)
        self._compact_auto_hide_seconds_input.setValue(8)
        self._compact_auto_hide_seconds_input.setFixedSize(136, 34)
        behavior.add_row(_tr("SettingsWindow.compact_auto_hide_seconds"), self._compact_auto_hide_seconds_input)

        self._compact_show_on_hover_enabled = SwitchButton(behavior.body)
        behavior.add_row(_tr("SettingsWindow.compact_show_on_hover"), self._compact_show_on_hover_enabled)

        self._build_compact_appearance(layout)
        self._build_compact_integrations(layout)
        commands = SettingsGroup(
            layout, _tr("SettingsWindow.compact_commands_title"), FluentIcon.COMMAND_PROMPT,
            collapsible=True, summary="@clear   ·   @stop   ·   @tokens",
        )
        commands.body_layout.addWidget(setting_hint(_tr("SettingsWindow.compact_commands_hint"), commands.body))
        command_list = QGridLayout()
        command_list.setHorizontalSpacing(16)
        command_list.setVerticalSpacing(10)
        command_list.setColumnStretch(1, 1)
        for index, name in enumerate(("clear", "stop", "tokens")):
            command = StrongBodyLabel("@" + name, commands.body)
            command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            command_list.addWidget(command, index, 0, Qt.AlignmentFlag.AlignTop)
            description = BodyLabel(_tr(f"SettingsWindow.compact_command_{name}"), commands.body)
            description.setWordWrap(True)
            command_list.addWidget(description, index, 1, Qt.AlignmentFlag.AlignTop)
        commands.body_layout.addLayout(command_list)

        layout.addWidget(setting_hint(_tr("SettingsWindow.compact_window_apply_hint"), page))
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch()
        reset_btn = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.compact_window_reset"), page)
        reset_btn.setFixedHeight(36)
        reset_btn.clicked.connect(self._reset_compact_window_config)
        actions.addWidget(reset_btn)
        save_btn = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), page)
        save_btn.setFixedHeight(36)
        save_btn.clicked.connect(lambda: self._save_compact_window_config())
        actions.addWidget(save_btn)
        layout.addLayout(actions)
        layout.addStretch()

        self._load_compact_window_config()
        self._style_compact_controls()
        self._connect_theme_changed(self._style_compact_controls)
        return page

    def _build_compact_appearance(self, layout):
        appearance = SettingsGroup(layout, _tr("SettingsWindow.compact_appearance"), FluentIcon.PALETTE)
        body = appearance.body
        backdrop = QWidget(body)
        backdrop.setObjectName("compactPreviewBackdrop")
        backdrop.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        backdrop.setStyleSheet("""
            QWidget#compactPreviewBackdrop {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #dae7fa, stop:0.55 #f9f7ff, stop:1 #f7dbe7);
                border-radius: 8px;
            }
        """)
        preview_layout = QHBoxLayout(backdrop)
        preview_layout.setContentsMargins(16, 12, 16, 12)
        self._compact_window_preview = QLabel(_tr("SettingsWindow.compact_preview_sample"), backdrop)
        self._compact_window_preview.setWordWrap(True)
        self._compact_window_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._compact_window_preview.setMinimumHeight(48)
        self._compact_window_preview.setMaximumWidth(320)
        preview_layout.addWidget(self._compact_window_preview)
        appearance.body_layout.addWidget(backdrop)

        self._compact_window_opacity_slider = Slider(Qt.Orientation.Horizontal, body)
        self._compact_window_opacity_slider.setRange(15, 100)
        self._compact_window_opacity_slider.setSingleStep(5)
        self._compact_window_opacity_slider.setValue(44)
        self._compact_window_opacity_value = BodyLabel(body)
        appearance.add_slider(
            _tr("SettingsWindow.compact_window_opacity"), self._compact_window_opacity_slider,
            self._compact_window_opacity_value,
        )
        self._compact_window_font_size_slider = Slider(Qt.Orientation.Horizontal, body)
        self._compact_window_font_size_slider.setRange(9, 22)
        self._compact_window_font_size_slider.setValue(12)
        self._compact_window_font_size_value = BodyLabel(body)
        appearance.add_slider(
            _tr("SettingsWindow.compact_window_font_size"), self._compact_window_font_size_slider,
            self._compact_window_font_size_value, _tr("SettingsWindow.compact_window_font_hint"),
        )
        self._compact_bg_color_btns = self._build_compact_color_row(
            appearance, _tr("SettingsWindow.compact_window_bg_color"),
            [
                (BANDORI_PRIMARY, "Bandori"),
                ("#e91e63", _tr("color.pink")),
                ("#9c27b0", _tr("color.purple")),
                ("#4caf50", _tr("color.green")),
                ("#ff9800", _tr("color.orange")),
                ("#f44336", _tr("color.red")),
                ("#00bcd4", _tr("color.cyan")),
                ("#607d8b", _tr("color.grey")),
                ("#ffffff", _tr("SettingsWindow.compact_white")),
            ],
        )
        self._compact_text_color_btns = self._build_compact_color_row(
            appearance, _tr("SettingsWindow.compact_window_text_color"),
            [
                ("#24242a", _tr("SettingsWindow.compact_ink")),
                ("#ffffff", _tr("SettingsWindow.compact_white")),
                ("#000000", _tr("SettingsWindow.compact_black")),
                ("#5b3150", _tr("SettingsWindow.compact_berry")),
                ("#254a6a", _tr("color.blue")),
                ("#315c3b", _tr("color.green")),
                ("#704b12", _tr("SettingsWindow.compact_gold")),
            ],
        )
        self._compact_contrast_hint = setting_hint(_tr("SettingsWindow.compact_low_contrast"), body)
        appearance.body_layout.addWidget(self._compact_contrast_hint)
        self._compact_window_opacity_slider.valueChanged.connect(self._refresh_compact_preview)
        self._compact_window_font_size_slider.valueChanged.connect(self._refresh_compact_preview)

    def _refresh_compact_preview(self):
        opacity = self._compact_window_opacity_slider.value()
        font_size = self._compact_window_font_size_slider.value()
        self._compact_window_opacity_value.setText(_tr("SettingsWindow.opacity_value", v=opacity))
        self._compact_window_font_size_value.setText(f"{font_size} px")
        paper = QColor(self._selected_compact_color(self._compact_bg_color_btns, BANDORI_PRIMARY))
        ink = self._selected_compact_color(self._compact_text_color_btns, "#24242a")
        # Match the native compact chat panel's alpha range (compact_paint/skin.rs).
        paper.setAlpha(min(226, max(92, opacity * 255 // 100 + 56)))
        self._compact_window_preview.setStyleSheet(f"""
            QLabel {{
                background-color: {paper.name(QColor.NameFormat.HexArgb)};
                color: {ink};
                font-size: {font_size}px;
                border: 1px solid {paper.name()};
                border-radius: 14px;
                padding: 8px 14px;
            }}
        """)
        # Compare the sample against the center of its backdrop; the real desktop varies.
        alpha = paper.alphaF()
        sample = QColor.fromRgbF(*(
            fg * alpha + bg * (1 - alpha)
            for fg, bg in zip(paper.getRgbF()[:3], QColor("#f9f7ff").getRgbF()[:3])
        ))
        low, high = sorted((_luminance(sample), _luminance(QColor(ink))))
        self._compact_contrast_hint.setVisible((high + 0.05) / (low + 0.05) < 3)

    def _build_compact_color_row(self, group, title: str, colors: list[tuple[str, str]]) -> list[QPushButton]:
        swatches = QWidget(group.body)
        row = QHBoxLayout(swatches)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        choices = QButtonGroup(swatches)
        for color_hex, color_name in colors:
            btn = QPushButton(swatches)
            btn.setFixedSize(32, 32)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAccessibleName(f"{title} · {color_name}")
            btn.setToolTip(f"{color_name}  {color_hex.upper()}")
            btn.setProperty("compact_color", color_hex)
            btn.toggled.connect(lambda checked, button=btn: button.setText("✓" if checked else ""))
            choices.addButton(btn)
            row.addWidget(btn)
        row.addStretch()
        choices.buttons()[0].setChecked(True)
        choices.buttonClicked.connect(self._pulse_button)
        choices.buttonClicked.connect(self._refresh_compact_preview)
        group.divider()
        group.add_field(title, swatches)
        return choices.buttons()

    def _style_compact_controls(self):
        dark = isDarkTheme()
        accent = accent_color(dark)
        idle = "#64646a" if dark else "#c6c6c9"
        focus = "#ffffff" if dark else "#171717"
        for btn in self._compact_bg_color_btns + self._compact_text_color_btns:
            color = QColor(btn.property("compact_color"))
            ink = "#000000" if _luminance(color) > 0.179 else "#ffffff"
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: {color.name()};
                    border: 1px solid {idle};
                    border-radius: 6px;
                    color: {ink};
                    font-size: 16px;
                    font-weight: 700;
                    padding: 0;
                }}
                QPushButton:checked, QPushButton:hover {{ border: 2px solid {accent}; }}
                QPushButton:focus {{ border: 2px solid {focus}; }}
            """)

    def _build_compact_integrations(self, layout):
        status = SettingsGroup(
            layout, _tr("SettingsWindow.compact_external_ai"), FluentIcon.CONNECT,
            collapsible=True, summary=_tr("SettingsWindow.compact_external_summary"),
        )
        body = status.body
        self._ai_event_overlay_enabled = SwitchButton(body)
        status.add_row(
            _tr("SettingsWindow.ai_event_overlay"), self._ai_event_overlay_enabled,
            _tr("SettingsWindow.ai_event_overlay_hint"),
        )
        self._ai_status_port_enabled = SwitchButton(body)
        status.add_row(_tr("SettingsWindow.ai_status_port"), self._ai_status_port_enabled)
        self._ai_status_port_input = SpinBox(body)
        self._ai_status_port_input.setRange(1024, 65535)
        self._ai_status_port_input.setValue(38472)
        self._ai_status_port_input.setFixedSize(144, 34)
        status.add_row(_tr("SettingsWindow.ai_status_port_number"), self._ai_status_port_input)
        self._ai_status_token_input = PasswordLineEdit(body)
        self._ai_status_token_input.setContextMenuPolicy(Qt.ContextMenuPolicy.DefaultContextMenu)
        self._ai_status_token_input.setFixedHeight(36)
        self._ai_status_token_input.setPlaceholderText(_tr("SettingsWindow.ai_status_token_placeholder"))
        reveal = self._ai_status_token_input.viewButton
        reveal.setAccessibleName(_tr("SettingsWindow.ai_status_reveal_token"))
        reveal.setToolTip(reveal.accessibleName())
        reveal.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        reveal.pressed.connect(lambda: self._ai_status_token_input.setPasswordVisible(True))
        reveal.released.connect(lambda: self._ai_status_token_input.setPasswordVisible(False))
        self._ai_status_copy_btn = PushButton(FluentIcon.COPY, _tr("Common.copy"), body)
        self._ai_status_copy_btn.setAccessibleName(_tr("SettingsWindow.chat_integration_copy_token"))
        self._ai_status_copy_btn.setFixedHeight(36)
        self._ai_status_copy_btn.clicked.connect(self._copy_ai_status_token)
        status.divider()
        status.add_field(
            _tr("SettingsWindow.ai_status_token"), self._ai_status_token_input,
            _tr("SettingsWindow.ai_status_port_hint"), action=self._ai_status_copy_btn,
        )
        # Users may prepare credentials before enabling the listener.
        self._ai_status_copy_btn.setEnabled(False)
        self._ai_status_token_input.textChanged.connect(
            lambda text: self._ai_status_copy_btn.setEnabled(bool(text.strip()))
        )

    def _copy_ai_status_token(self):
        QApplication.clipboard().setText(self._ai_status_token_input.text().strip())
        InfoBar.success(
            _tr("SettingsWindow.chat_integration_token_copied_title"),
            _tr("SettingsWindow.chat_integration_token_copied_content"),
            duration=1600, position=InfoBarPosition.TOP, parent=self,
        )

    def _compact_config_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_compact_ai_window_enabled",
                "_compact_auto_hide_enabled",
                "_compact_auto_hide_seconds_input",
                "_compact_show_on_hover_enabled",
                "_ai_event_overlay_enabled",
                "_ai_status_port_enabled",
                "_ai_status_port_input",
                "_ai_status_token_input",
                "_compact_window_opacity_slider",
                "_compact_window_opacity_value",
                "_compact_window_font_size_slider",
                "_compact_window_font_size_value",
                "_compact_bg_color_btns",
                "_compact_text_color_btns",
            )
        )

    @staticmethod
    def _selected_compact_color(buttons: list[QPushButton], fallback: str) -> str:
        for btn in buttons:
            if btn.isChecked():
                return btn.property("compact_color")
        return fallback

    @staticmethod
    def _set_compact_color_selection(buttons: list[QPushButton], color: str):
        normalized = QColor(color).name().lower() if QColor(color).isValid() else ""
        selected = False
        for btn in buttons:
            btn_color = QColor(btn.property("compact_color")).name().lower()
            checked = bool(normalized and btn_color == normalized)
            btn.setChecked(checked)
            selected = selected or checked
        if not selected and buttons:
            buttons[0].setChecked(True)

    def _load_compact_window_config(self):
        if not self._compact_config_widgets_ready():
            return
        config = self._cfg or {}
        self._compact_ai_window_enabled.setChecked(bool(config.get("compact_ai_window_enabled", False)))
        self._compact_auto_hide_enabled.setChecked(bool(config.get("compact_ai_window_auto_hide", False)))
        self._compact_auto_hide_seconds_input.setValue(
            clamp_int(config.get("compact_ai_window_auto_hide_seconds", 8), 1, 600, 8)
        )
        self._compact_show_on_hover_enabled.setChecked(bool(config.get("compact_ai_window_show_on_hover", True)))
        self._ai_event_overlay_enabled.setChecked(bool(config.get("ai_event_overlay_enabled", False)))
        self._ai_status_port_enabled.setChecked(bool(config.get("ai_status_port_enabled", False)))
        self._ai_status_port_input.setValue(clamp_int(config.get("ai_status_port", 38472), 1024, 65535, 38472))
        self._ai_status_token_input.setText(str(config.get("ai_status_token", "") or ""))
        self._compact_window_opacity_slider.setValue(clamp_int(config.get("compact_ai_window_opacity", 44), 15, 100, 44))
        self._compact_window_font_size_slider.setValue(clamp_int(config.get("compact_ai_window_font_size", 12), 9, 22, 12))
        bg_color = config.get("compact_ai_window_background_color", "") or config.get("user_avatar_color", BANDORI_PRIMARY)
        text_color = config.get("compact_ai_window_text_color", "#24242a")
        self._set_compact_color_selection(self._compact_bg_color_btns, bg_color)
        self._set_compact_color_selection(self._compact_text_color_btns, text_color)
        self._refresh_compact_preview()

    def _compact_window_settings_data(self) -> dict:
        if not self._cfg:
            return {}
        data = {
            "compact_ai_window_enabled": self._cfg.get("compact_ai_window_enabled", False),
            "compact_ai_window_auto_hide": self._cfg.get("compact_ai_window_auto_hide", False),
            "compact_ai_window_auto_hide_seconds": clamp_int(
                self._cfg.get("compact_ai_window_auto_hide_seconds", 8), 1, 600, 8
            ),
            "compact_ai_window_show_on_hover": self._cfg.get("compact_ai_window_show_on_hover", True),
            "compact_ai_window_opacity": self._cfg.get("compact_ai_window_opacity", 44),
            "compact_ai_window_font_size": self._cfg.get("compact_ai_window_font_size", 12),
            "compact_ai_window_background_color": self._cfg.get("compact_ai_window_background_color", ""),
            "compact_ai_window_text_color": self._cfg.get("compact_ai_window_text_color", "#24242a"),
            "ai_event_overlay_enabled": self._cfg.get("ai_event_overlay_enabled", False),
            "ai_status_port_enabled": self._cfg.get("ai_status_port_enabled", False),
            "ai_status_port": clamp_int(self._cfg.get("ai_status_port", 38472), 1024, 65535, 38472),
            "ai_status_token": self._cfg.get("ai_status_token", ""),
        }
        if self._compact_window_reset_position_pending:
            data["compact_ai_window_reset_position"] = True
        return data

    def _save_compact_window_config(self, show_info: bool = True, emit_update: bool = False) -> bool:
        if not self._cfg or not self._compact_config_widgets_ready():
            return True
        self._cfg.set("compact_ai_window_enabled", self._compact_ai_window_enabled.isChecked())
        self._cfg.set("compact_ai_window_auto_hide", self._compact_auto_hide_enabled.isChecked())
        self._cfg.set("compact_ai_window_auto_hide_seconds", self._compact_auto_hide_seconds_input.value())
        self._cfg.set("compact_ai_window_show_on_hover", self._compact_show_on_hover_enabled.isChecked())
        self._cfg.set("compact_ai_window_opacity", self._compact_window_opacity_slider.value())
        self._cfg.set("compact_ai_window_font_size", self._compact_window_font_size_slider.value())
        self._cfg.set("compact_ai_window_background_color", self._selected_compact_color(self._compact_bg_color_btns, BANDORI_PRIMARY))
        self._cfg.set("compact_ai_window_text_color", self._selected_compact_color(self._compact_text_color_btns, "#24242a"))
        self._cfg.set("ai_event_overlay_enabled", self._ai_event_overlay_enabled.isChecked())
        ai_status_enabled = self._ai_status_port_enabled.isChecked()
        ai_status_token = self._ai_status_token_input.text().strip()
        if ai_status_enabled and not ai_status_token:
            # Never persist an enabled port without a token: an unauthenticated
            # loopback port can be driven by any local process or web page.
            ai_status_token = secrets.token_urlsafe(18)
            self._ai_status_token_input.setText(ai_status_token)
        self._cfg.set("ai_status_port_enabled", ai_status_enabled)
        self._cfg.set("ai_status_port", self._ai_status_port_input.value())
        self._cfg.set("ai_status_token", ai_status_token)
        try:
            if not self._config_save_deferred():
                _require_config_saved(self._cfg)
            if emit_update:
                self.settings_changed.emit(self._compact_window_settings_data())
                self._compact_window_reset_position_pending = False
            if show_info:
                InfoBar.success(
                    _tr("SettingsWindow.compact_window_saved_title"),
                    _tr("SettingsWindow.compact_window_saved_content"),
                    duration=2000,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )
            return True
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.compact_window_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    def _reset_compact_window_config(self):
        if not self._cfg or not self._compact_config_widgets_ready():
            return
        avatar_color = self._cfg.get("user_avatar_color", BANDORI_PRIMARY)
        self._compact_window_opacity_slider.setValue(44)
        self._set_compact_color_selection(self._compact_bg_color_btns, avatar_color)
        self._set_compact_color_selection(self._compact_text_color_btns, "#24242a")
        self._refresh_compact_preview()
        self._compact_window_reset_position_pending = True
