from settings_window.transactions import commit_settings, config_action
import json
import os

from settings_window.constants import (
    BodyLabel, FluentIcon, InfoBar, InfoBarPosition, PrimaryPushButton, PushButton, QApplication,
    QDesktopServices, QIntValidator, QSizePolicy, QUrl, QVBoxLayout, QWidget, Qt, StrongBodyLabel,
    SwitchButton, _fluent_scrollbar_qss, _tr, _wrap_label, app_base_dir, isDarkTheme,
)
from settings_window.setting_cards import AdaptiveRow, SettingsGroup, _label_control, page_layout, setting_hint
from settings_window.widgets import FluentContextLineEdit, JsonCodeEdit
from settings_window.workers import McpConnectionTestWorker, start_settings_worker


class MCPPageMixin:
    def _build_mcp_computer_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("mcpComputerPage")
        layout = page_layout(
            page, _tr("SettingsWindow.mcp_computer_title"), _tr("SettingsWindow.mcp_computer_subtitle"),
            name="ScreenTools", accent="#64748b",
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        # A top-aligned box can clamp the screen form to its unwrapped
        # size hint. Place any spare space below the controls instead.
        layout.setAlignment(Qt.AlignmentFlag(0))
        layout.addWidget(self._build_screen_awareness_section(page), 0, Qt.AlignmentFlag.AlignTop)
        self._build_mcp_tools(page, layout)
        self._build_computer_controls(page, layout)
        save_btn = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.mcp_save_all"), page)
        save_btn.setFixedHeight(36)
        save_btn.clicked.connect(self._save_screen_tools_config)
        layout.addWidget(save_btn)
        layout.addStretch()
        self._load_mcp_computer_config()
        self._style_mcp_computer_page(page)
        self._connect_theme_changed(lambda: self._style_mcp_computer_page(page))
        return page

    def _build_mcp_tools(self, page, layout):
        self._llm_mcp_enabled = SwitchButton(page)
        _label_control(self._llm_mcp_enabled, _tr("SettingsWindow.llm_mcp_enabled"), "")
        group = SettingsGroup(
            layout, _tr("SettingsWindow.mcp_title"), FluentIcon.CONNECT,
            header_action=self._llm_mcp_enabled, summary=_tr("SettingsWindow.mcp_capability_hint"),
        )
        group.setObjectName("mcpToolsPanel")
        self._llm_hide_tool_call_details = SwitchButton(group.body)
        self._llm_mcp_use_native = SwitchButton(group.body)
        for key, switch in (
            ("llm_hide_tool_call_details", self._llm_hide_tool_call_details),
            ("llm_mcp_use_native", self._llm_mcp_use_native),
        ):
            hint = _tr("SettingsWindow." + key + "_hint")
            group.add_row(_tr("SettingsWindow." + key), switch, hint)
            switch.setToolTip(hint)

        drawer = self._mcp_servers_drawer = SettingsGroup(
            layout, _tr("SettingsWindow.llm_mcp_servers"), FluentIcon.CODE, collapsible=True,
            expanded=bool(self._cfg and (self._cfg.get("llm_mcp_enabled") or self._cfg.get("llm_mcp_servers"))),
        )
        drawer.setObjectName("mcpServersDrawer")
        drawer.body_layout.addWidget(setting_hint(_tr("SettingsWindow.llm_mcp_servers_hint"), drawer.body))
        editor = self._llm_mcp_servers_text = JsonCodeEdit(drawer.body)
        editor.setAccessibleName(_tr("SettingsWindow.llm_mcp_servers"))
        editor.setPlaceholderText(self._default_mcp_servers_json())
        editor.setFixedHeight(240)
        drawer.body_layout.addWidget(editor)
        buttons = []
        for icon, key, action in (
            (FluentIcon.INFO, "mcp_open_guide", self._open_mcp_guide),
            (FluentIcon.SYNC, "mcp_format_json", self._format_mcp_servers_json),
            (FluentIcon.COPY, "mcp_copy_json", self._copy_mcp_servers_json),
            (FluentIcon.WIFI, "mcp_test_connection", self._test_mcp_connection),
        ):
            button = PushButton(icon, _tr("SettingsWindow." + key), drawer.body)
            button.setFixedHeight(36)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(action)
            buttons.append(button)
        breakpoint = 2 * max(b.sizeHint().width() for b in buttons) + 10
        for pair in (buttons[:2], buttons[2:]):
            actions = AdaptiveRow(drawer.body, breakpoint)
            for button in pair:
                actions.row.addWidget(button, 1)
            drawer.body_layout.addWidget(actions)
        self._llm_mcp_enabled.checkedChanged.connect(
            lambda enabled: drawer.setExpanded(True) if enabled else None)

    def _build_computer_controls(self, page, layout):
        self._computer_use_enabled = SwitchButton(page)
        _label_control(self._computer_use_enabled, _tr("SettingsWindow.computer_use_enabled"),
                       _tr("SettingsWindow.computer_use_risk_text"))
        computer = SettingsGroup(
            layout, _tr("SettingsWindow.computer_use_title"), FluentIcon.APPLICATION,
            header_action=self._computer_use_enabled,
        )
        computer.setObjectName("computerUsePanel")
        risk_panel = QWidget(computer.body)
        risk_panel.setObjectName("mcpRiskPanel")
        risk_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        risk_layout = QVBoxLayout(risk_panel)
        risk_layout.setContentsMargins(12, 10, 12, 10)
        risk_layout.setSpacing(4)
        risk_layout.addWidget(_wrap_label(StrongBodyLabel(_tr("SettingsWindow.computer_use_risk_title"), risk_panel)))
        risk_layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.computer_use_risk_text"), risk_panel)))
        computer.body_layout.addWidget(risk_panel)
        perms = self._computer_permissions = SettingsGroup(
            layout, _tr("SettingsWindow.computer_permissions"), FluentIcon.CERTIFICATE,
            collapsible=True, expanded=bool(self._cfg and self._cfg.get("computer_use_enabled")),
        )
        perms.setObjectName("computerUsePermsDrawer")
        for key in (
            "computer_use_auto_detect", "computer_use_send_screenshots", "computer_use_allow_screenshot",
            "computer_use_allow_mouse", "computer_use_allow_keyboard", "computer_use_allow_clipboard",
            "computer_use_allow_wait",
        ):
            switch = SwitchButton(perms.body)
            setattr(self, "_" + key, switch)
            perms.add_row(_tr("SettingsWindow." + key), switch)
        width = self._computer_use_max_screenshot_width = FluentContextLineEdit(perms.body)
        width.setValidator(QIntValidator(640, 1920, width))
        width.setFixedSize(120, 36)
        perms.add_row(_tr("SettingsWindow.computer_use_max_screenshot_width"), width, "640–1920 px")
        perms.body_layout.addWidget(setting_hint(_tr("SettingsWindow.computer_use_hint"), perms.body))
        self._computer_use_enabled.checkedChanged.connect(
            lambda enabled: perms.setExpanded(True) if enabled else None)

    def _style_mcp_computer_page(self, page: QWidget):
        dark = isDarkTheme()
        risk_bg = "#362c1c" if dark else "#fff4e5"
        risk_border = "#8a5b20" if dark else "#ffd599"
        text_border = "#4a4a4a" if dark else "#d8d8d8"
        input_bg = "#2b2b2b" if dark else "#ffffff"
        text = "#f7f7fb" if dark else "#1f2328"
        neutral_bg = "#303033" if dark else "#f1f3f6"
        running_bg = "#1d2b3a" if dark else "#eef5ff"
        error_bg = "#3a2024" if dark else "#fdecec"
        page.setStyleSheet(f"""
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
            #mcpRiskPanel {{
                background: {risk_bg};
                border: 1px solid {risk_border};
                border-radius: 8px;
            }}
            #mcpRiskPanel QLabel {{
                background: transparent;
            }}
            QPlainTextEdit#JsonCodeEdit, FluentContextLineEdit {{
                color: {text};
                background: {input_bg};
                border: 1px solid {text_border};
                border-radius: 6px;
                padding: 6px;
            }}
            QPlainTextEdit#JsonCodeEdit {{
                padding-left: 0px;
            }}
            QPlainTextEdit#JsonCodeEdit:focus, FluentContextLineEdit:focus {{
                border-bottom: 2px solid {"#c2c6cb" if dark else "#54595f"};
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """)
        self._refresh_theme_widget_styles(page)
        self._refresh_json_code_edit_theme(self._llm_mcp_servers_text)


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
        start_settings_worker(self, self._mcp_test_worker)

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

    @config_action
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
                yield commit_settings(self)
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

    @config_action
    def _save_screen_tools_config(self):
        if not (yield self._save_mcp_computer_config(show_info=False)):
            return
        self._save_screen_awareness_config()
