from settings_window.constants import *
from settings_window.widgets import *
from settings_window.workers import *


class MCPPageMixin:

    def _build_mcp_computer_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("mcpComputerPage")
        page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        page.setMinimumWidth(0)
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)
        layout.addWidget(_wrap_label(TitleLabel(_tr("SettingsWindow.mcp_computer_title"), page)))
        subtitle = _wrap_label(BodyLabel(_tr("SettingsWindow.mcp_computer_subtitle"), page))
        subtitle.setObjectName("screenAwarenessHint")
        layout.addWidget(subtitle)
        layout.addWidget(self._build_screen_awareness_section(page))

        def section(name, title_key, switch):
            card = QWidget(page)
            card.setObjectName(name)
            card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            content = QVBoxLayout(card)
            content.setContentsMargins(18, 16, 18, 16)
            content.setSpacing(12)
            header = QHBoxLayout()
            label = _wrap_label(StrongBodyLabel(_tr(title_key), card))
            label.setObjectName("settingsCardTitle")
            header.addWidget(label, 1)
            switch.setAccessibleName(_tr(title_key))
            header.addWidget(switch)
            content.addLayout(header)
            layout.addWidget(card)
            return card, content

        self._llm_mcp_enabled = SwitchButton(page)
        mcp, mcp_layout = section("mcpToolsPanel", "SettingsWindow.mcp_title", self._llm_mcp_enabled)
        mcp_layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.mcp_capability_hint"), mcp)))
        self._llm_hide_tool_call_details = SwitchButton(mcp)
        self._llm_mcp_use_native = SwitchButton(mcp)
        for key, switch in (
            ("llm_hide_tool_call_details", self._llm_hide_tool_call_details),
            ("llm_mcp_use_native", self._llm_mcp_use_native),
        ):
            self._add_switch_row(mcp_layout, mcp, _tr("SettingsWindow." + key), switch)
            switch.setToolTip(_tr("SettingsWindow." + key + "_hint"))

        self._mcp_servers_drawer = DisclosureSection(
            _tr("SettingsWindow.llm_mcp_servers"), mcp,
            expanded=bool(self._cfg and (self._cfg.get("llm_mcp_enabled") or self._cfg.get("llm_mcp_servers"))))
        self._mcp_servers_drawer.setObjectName("mcpServersDrawer")
        mcp_layout.addWidget(self._mcp_servers_drawer)
        servers_layout = self._mcp_servers_drawer.body_layout
        self._llm_mcp_servers_text = JsonCodeEdit(self._mcp_servers_drawer.body)
        self._llm_mcp_servers_text.setPlaceholderText(self._default_mcp_servers_json())
        self._llm_mcp_servers_text.setFixedHeight(240)
        servers_layout.addWidget(self._llm_mcp_servers_text)
        mcp_btn_grid = QGridLayout()
        mcp_btn_grid.setHorizontalSpacing(8)
        mcp_btn_grid.setVerticalSpacing(8)
        mcp_btn_grid.setColumnStretch(0, 1)
        mcp_btn_grid.setColumnStretch(1, 1)
        for index, (icon, key, action) in enumerate((
            (FluentIcon.INFO, "mcp_open_guide", self._open_mcp_guide),
            (FluentIcon.SYNC, "mcp_format_json", self._format_mcp_servers_json),
            (FluentIcon.COPY, "mcp_copy_json", self._copy_mcp_servers_json),
            (FluentIcon.WIFI, "mcp_test_connection", self._test_mcp_connection),
        )):
            button = PushButton(icon, _tr("SettingsWindow." + key), self._mcp_servers_drawer.body)
            button.setMinimumWidth(0)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, button.sizePolicy().verticalPolicy())
            button.clicked.connect(action)
            mcp_btn_grid.addWidget(button, index // 2, index % 2)
        servers_layout.addLayout(mcp_btn_grid)
        servers_layout.addWidget(_wrap_label(BodyLabel(
            _tr("SettingsWindow.llm_mcp_servers_hint"), self._mcp_servers_drawer.body)))
        self._llm_mcp_enabled.checkedChanged.connect(
            lambda enabled: self._mcp_servers_drawer.setExpanded(True) if enabled else None)

        self._computer_use_enabled = SwitchButton(page)
        computer, computer_layout = section(
            "computerUsePanel", "SettingsWindow.computer_use_title", self._computer_use_enabled)
        risk_panel = QWidget(computer)
        risk_panel.setObjectName("mcpRiskPanel")
        risk_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        risk_layout = QVBoxLayout(risk_panel)
        risk_layout.setContentsMargins(12, 10, 12, 10)
        risk_layout.setSpacing(4)
        risk_layout.addWidget(StrongBodyLabel(_tr("SettingsWindow.computer_use_risk_title"), risk_panel))
        risk_layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.computer_use_risk_text"), risk_panel)))
        computer_layout.addWidget(risk_panel)
        self._computer_permissions = DisclosureSection(
            _tr("SettingsWindow.computer_permissions", default="操作权限"), computer,
            expanded=bool(self._cfg and self._cfg.get("computer_use_enabled")))
        self._computer_permissions.setObjectName("computerUsePermsDrawer")
        computer_layout.addWidget(self._computer_permissions)
        permissions = self._computer_permissions.body_layout
        permission_grid = QGridLayout()
        permission_grid.setColumnStretch(0, 1)
        permission_grid.setColumnStretch(1, 1)
        permission_grid.setHorizontalSpacing(18)
        permission_grid.setVerticalSpacing(12)
        for index, key in enumerate((
            "computer_use_auto_detect", "computer_use_send_screenshots", "computer_use_allow_screenshot",
            "computer_use_allow_mouse", "computer_use_allow_keyboard", "computer_use_allow_clipboard",
            "computer_use_allow_wait",
        )):
            cell = QWidget(self._computer_permissions.body)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            switch = SwitchButton(cell)
            setattr(self, "_" + key, switch)
            self._add_switch_row(cell_layout, cell, _tr("SettingsWindow." + key), switch)
            permission_grid.addWidget(cell, index // 2, index % 2)
        permissions.addLayout(permission_grid)
        screenshot_row = QHBoxLayout()
        screenshot_row.setSpacing(8)
        screenshot_row.addWidget(_wrap_label(BodyLabel(
            _tr("SettingsWindow.computer_use_max_screenshot_width"), self._computer_permissions.body)), 1)
        self._computer_use_max_screenshot_width = FluentContextLineEdit(self._computer_permissions.body)
        self._computer_use_max_screenshot_width.setValidator(QIntValidator(640, 1920, self._computer_use_max_screenshot_width))
        self._computer_use_max_screenshot_width.setFixedHeight(36)
        self._computer_use_max_screenshot_width.setMaximumWidth(120)
        screenshot_row.addWidget(self._computer_use_max_screenshot_width)
        permissions.addLayout(screenshot_row)
        permissions.addWidget(_wrap_label(BodyLabel(
            _tr("SettingsWindow.computer_use_hint"), self._computer_permissions.body)))
        self._computer_use_enabled.checkedChanged.connect(
            lambda enabled: self._computer_permissions.setExpanded(True) if enabled else None)

        save_btn = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), page)
        save_btn.clicked.connect(self._save_screen_tools_config)
        layout.addWidget(save_btn, 0, Qt.AlignmentFlag.AlignRight)
        layout.addStretch()
        self._load_mcp_computer_config()
        self._load_screen_awareness_controls()
        self._style_mcp_computer_page(page)
        self._connect_theme_changed(lambda: self._style_mcp_computer_page(page))
        return page

    def _add_switch_row(self, layout: QVBoxLayout, page: QWidget, label: str, switch: SwitchButton):
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(_wrap_label(BodyLabel(label, page)), 1)
        row.addWidget(switch)
        layout.addLayout(row)

    def _style_mcp_computer_page(self, page: QWidget):
        dark = isDarkTheme()
        page_bg = _BG_DARK if dark else _BG_LIGHT
        risk_bg = "#2a2022" if dark else "#fff4e5"
        risk_border = "#8a5b20" if dark else "#ffd599"
        text_border = "#4a4a4a" if dark else "#d8d8d8"
        input_bg = "#2b2b2b" if dark else "#ffffff"
        text = "#f7f7fb" if dark else "#1f2328"
        screen_panel_bg = "#252525" if dark else "#ffffff"
        screen_panel_border = "#3b3b3b" if dark else "#d8e3ef"
        muted = "#a7b0bf" if dark else "#687385"
        neutral_bg = "#2c2d30" if dark else "#f6f8fa"
        running_bg = "#1d2b3a" if dark else "#eef5ff"
        error_bg = "#3a2024" if dark else "#fdecec"
        warning_text = "#f0b44c" if dark else "#8a4d00"
        page.setStyleSheet(f"""
            QWidget#mcpComputerPage {{
                background: {page_bg};
            }}
            QWidget#screenAwarenessPanel, QWidget#mcpToolsPanel, QWidget#computerUsePanel {{
                background: {screen_panel_bg};
                border: 1px solid {screen_panel_border};
                border-radius: 12px;
            }}
            BodyLabel, StrongBodyLabel {{
                color: {text};
            }}
            StrongBodyLabel#settingsCardTitle {{
                font-size: 16px;
                font-weight: 600;
            }}
            BodyLabel#screenPrivacySummary, BodyLabel#disclosureSummary {{
                color: {muted};
                font-size: 13px;
            }}
            BodyLabel#screenVisionWarning, BodyLabel#disclosureSummary[privacySensitive="true"] {{
                color: {warning_text};
                font-size: 14px;
            }}
            QToolButton#disclosureToggle {{
                color: {text};
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                font-size: 14px;
                font-weight: 600;
                padding: 6px;
            }}
            QToolButton#disclosureToggle:focus {{
                border-color: {BANDORI_PRIMARY};
            }}
            QWidget#screenStatusBanner {{
                background: {neutral_bg};
                border-left: 3px solid #8c95a6;
                border-radius: 6px;
            }}
            QWidget#screenStatusBanner[statusTone="running"] {{
                background: {running_bg};
                border-left-color: #4ea1ff;
            }}
            QWidget#screenStatusBanner[statusTone="warning"] {{
                background: {risk_bg};
                border-left-color: {risk_border};
            }}
            QWidget#screenStatusBanner[statusTone="error"] {{
                background: {error_bg};
                border-left-color: #d13438;
            }}
            BodyLabel#screenAwarenessHint,
            BodyLabel#carePolicyHint {{
                color: {muted};
                font-size: 13px;
            }}
            #mcpRiskPanel {{
                background: {risk_bg};
                border: 1px solid {risk_border};
                border-radius: 8px;
            }}
            #mcpRiskPanel QLabel {{
                background: transparent;
            }}
            QTextEdit, QPlainTextEdit, QLineEdit {{
                color: {text};
                background: {input_bg};
                border: 1px solid {text_border};
                border-radius: 6px;
                padding: 6px;
            }}
            QPlainTextEdit#JsonCodeEdit {{
                padding-left: 0px;
                selection-background-color: {BANDORI_PRIMARY};
            }}
            QSpinBox {{
                color: {text};
                font-size: 14px;
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """)
        self._refresh_theme_widget_styles(page)
        self._refresh_json_code_edit_theme(getattr(self, "_llm_mcp_servers_text", None))

    def _mcp_computer_widgets_ready(self) -> bool:
        return all(
            hasattr(self, name)
            for name in (
                "_llm_hide_tool_call_details",
                "_llm_mcp_enabled",
                "_llm_mcp_use_native",
                "_llm_mcp_servers_text",
                "_computer_use_enabled",
                "_computer_use_auto_detect",
                "_computer_use_send_screenshots",
                "_computer_use_allow_screenshot",
                "_computer_use_allow_mouse",
                "_computer_use_allow_keyboard",
                "_computer_use_allow_clipboard",
                "_computer_use_allow_wait",
                "_computer_use_max_screenshot_width",
            )
        )

    def _default_mcp_servers_json(self) -> str:
        project_dir = str(app_base_dir()).replace("\\", "/")
        sample = [
            {
                "enabled": True,
                "label": "filesystem",
                "transport": "stdio",
                "command": "python",
                "args": ["filesystem_mcp_server.py", "~/Documents"],
                "cwd": project_dir,
                "allowed_tools": [],
                "require_approval": "always",
            },
            {
                "enabled": True,
                "label": "remote_docs",
                "transport": "native",
                "url": "https://example.com/mcp",
                "allowed_tools": [],
                "require_approval": "never",
            },
        ]
        return json.dumps(sample, ensure_ascii=False, indent=2)

    def _load_mcp_computer_config(self):
        if not self._cfg or not self._mcp_computer_widgets_ready():
            return
        self._llm_hide_tool_call_details.setChecked(bool(self._cfg.get("llm_hide_tool_call_details", True)))
        self._llm_mcp_enabled.setChecked(bool(self._cfg.get("llm_mcp_enabled", False)))
        self._llm_mcp_use_native.setChecked(bool(self._cfg.get("llm_mcp_use_native", True)))
        servers = self._cfg.get("llm_mcp_servers", [])
        self._llm_mcp_servers_text.setPlainText(json.dumps(servers if isinstance(servers, list) else [], ensure_ascii=False, indent=2))
        self._computer_use_enabled.setChecked(bool(self._cfg.get("computer_use_enabled", False)))
        self._computer_use_auto_detect.setChecked(bool(self._cfg.get("computer_use_auto_detect", True)))
        self._computer_use_send_screenshots.setChecked(bool(self._cfg.get("computer_use_send_screenshots", True)))
        self._computer_use_allow_screenshot.setChecked(bool(self._cfg.get("computer_use_allow_screenshot", True)))
        self._computer_use_allow_mouse.setChecked(bool(self._cfg.get("computer_use_allow_mouse", False)))
        self._computer_use_allow_keyboard.setChecked(bool(self._cfg.get("computer_use_allow_keyboard", False)))
        self._computer_use_allow_clipboard.setChecked(bool(self._cfg.get("computer_use_allow_clipboard", False)))
        self._computer_use_allow_wait.setChecked(bool(self._cfg.get("computer_use_allow_wait", True)))
        self._computer_use_max_screenshot_width.setText(str(self._cfg.get("computer_use_max_screenshot_width", 1280)))

    def _parse_mcp_servers_text(self) -> list[dict] | None:
        text = self._llm_mcp_servers_text.toPlainText().strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self._reveal_mcp_servers_error()
            line = max(1, int(getattr(exc, "lineno", 1) or 1))
            column = max(1, int(getattr(exc, "colno", 1) or 1))
            InfoBar.error(
                _tr("SettingsWindow.mcp_json_invalid_title", default="MCP JSON 有误"),
                _tr(
                    "SettingsWindow.mcp_json_invalid_content",
                    default="JSON 格式错误（第 {line} 行，第 {column} 列）：{error}\n可填 [] 临时禁用 MCP，或点击“格式化 JSON”检查结构。",
                    line=line,
                    column=column,
                    error=str(exc),
                ),
                duration=3500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return None
        if not isinstance(data, list):
            self._reveal_mcp_servers_error()
            InfoBar.error(
                _tr("SettingsWindow.mcp_json_invalid_title", default="MCP JSON 有误"),
                _tr("SettingsWindow.mcp_json_must_be_list", default="MCP 服务器配置必须是数组。"),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return None
        return data

    def _reveal_mcp_servers_error(self):
        drawer = getattr(self, "_mcp_servers_drawer", None)
        if drawer is not None:
            drawer.setExpanded(True)
            self._llm_mcp_servers_text.setFocus(Qt.FocusReason.OtherFocusReason)

    def _format_mcp_servers_json(self):
        if not self._mcp_computer_widgets_ready():
            return
        data = self._parse_mcp_servers_text()
        if data is None:
            return
        self._llm_mcp_servers_text.setPlainText(json.dumps(data, ensure_ascii=False, indent=2))

    def _copy_mcp_servers_json(self):
        if not self._mcp_computer_widgets_ready():
            return
        QApplication.clipboard().setText(self._llm_mcp_servers_text.toPlainText())
        InfoBar.success(
            _tr("SettingsWindow.mcp_json_copied_title", default="已复制"),
            _tr("SettingsWindow.mcp_json_copied_content", default="MCP JSON 已复制为纯文本。"),
            duration=1600,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _test_mcp_connection(self):
        if not self._mcp_computer_widgets_ready():
            return
        servers = self._parse_mcp_servers_text()
        if servers is None:
            return
        if not self._llm_mcp_enabled.isChecked():
            InfoBar.warning(
                _tr("SettingsWindow.mcp_test_disabled_title", default="MCP 未启用"),
                _tr("SettingsWindow.mcp_test_disabled_content", default="请先打开\u201c启用 MCP 工具\u201d，再测试连接。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        if not any(isinstance(server, dict) and server.get("enabled", True) for server in servers):
            InfoBar.warning(
                _tr("SettingsWindow.mcp_test_empty_title", default="没有可测试的 MCP"),
                _tr("SettingsWindow.mcp_test_empty_content", default="MCP 服务器 JSON 里没有启用的服务器。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        if hasattr(self, "_mcp_test_worker") and self._mcp_test_worker is not None and self._mcp_test_worker.isRunning():
            self._retire_settings_worker(self._mcp_test_worker)
        config = {
            "llm_mcp_enabled": True,
            "llm_mcp_use_native": self._llm_mcp_use_native.isChecked(),
            "llm_mcp_servers": servers,
        }
        self._mcp_test_worker = McpConnectionTestWorker(config, parent=self)
        self._mcp_test_worker.finished.connect(self._on_mcp_test_finished)
        self._mcp_test_worker.error.connect(self._on_mcp_test_error)
        self._mcp_test_worker.start()

    def _on_mcp_test_finished(self, details: str):
        if self.sender() is not getattr(self, "_mcp_test_worker", None):
            return
        self._mcp_test_worker = None
        InfoBar.success(
            _tr("SettingsWindow.mcp_test_success_title", default="MCP 连接成功"),
            details,
            duration=6000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _on_mcp_test_error(self, details: str):
        if self.sender() is not getattr(self, "_mcp_test_worker", None):
            return
        self._mcp_test_worker = None
        InfoBar.error(
            _tr("SettingsWindow.mcp_test_failed_title", default="MCP 连接失败"),
            details,
            duration=8000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _open_mcp_guide(self):
        path = os.path.join(app_base_dir(), "MCP_COMPUTER_USE_GUIDE.md")
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _save_mcp_computer_config(self, show_info: bool = True):
        if not self._cfg or not self._mcp_computer_widgets_ready():
            return True
        servers = self._parse_mcp_servers_text()
        if servers is None:
            return False
        try:
            max_width = int(self._computer_use_max_screenshot_width.text().strip() or "1280")
        except ValueError:
            max_width = 1280
        max_width = max(640, min(1920, max_width))
        self._cfg.set("llm_hide_tool_call_details", self._llm_hide_tool_call_details.isChecked())
        self._cfg.set("llm_mcp_enabled", self._llm_mcp_enabled.isChecked())
        self._cfg.set("llm_mcp_use_native", self._llm_mcp_use_native.isChecked())
        self._cfg.set("llm_mcp_servers", servers)
        self._cfg.set("computer_use_enabled", self._computer_use_enabled.isChecked())
        self._cfg.set("computer_use_auto_detect", self._computer_use_auto_detect.isChecked())
        self._cfg.set("computer_use_send_screenshots", self._computer_use_send_screenshots.isChecked())
        self._cfg.set("computer_use_max_screenshot_width", max_width)
        self._cfg.set("computer_use_allow_screenshot", self._computer_use_allow_screenshot.isChecked())
        self._cfg.set("computer_use_allow_mouse", self._computer_use_allow_mouse.isChecked())
        self._cfg.set("computer_use_allow_keyboard", self._computer_use_allow_keyboard.isChecked())
        self._cfg.set("computer_use_allow_clipboard", self._computer_use_allow_clipboard.isChecked())
        self._cfg.set("computer_use_allow_wait", self._computer_use_allow_wait.isChecked())
        try:
            if not self._config_save_deferred():
                _require_config_saved(self._cfg)
            if not show_info:
                return True
            InfoBar.success(
                _tr("SettingsWindow.mcp_saved_title", default="屏幕感知与工具控制已保存"),
                _tr("SettingsWindow.mcp_saved_content", default="屏幕感知和工具配置已更新。"),
                duration=2200,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return True
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.mcp_save_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    def _save_screen_tools_config(self):
        if not self._save_mcp_computer_config(show_info=False):
            return
        self._save_screen_awareness_config()
