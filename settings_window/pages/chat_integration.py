from settings_window.transactions import SavedValues, commit_settings, config_action
import json
import os
import secrets
import urllib.parse

from PySide6.QtCore import QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QIntValidator, QKeySequence
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QMessageBox, QSizePolicy, QWidget,
)
from qfluentwidgets import (
    FluentIcon, InfoBar, InfoBarPosition, LineEdit, PasswordLineEdit, PrimaryPushButton,
    PushButton, SpinBox, SwitchButton, ToolButton, isDarkTheme,
)

from bandori_core.database_manager import DatabaseManager
from bandori_core.process_utils import app_base_dir, clamp_int
from settings_window.constants import _fluent_scrollbar_qss, _tr
from settings_window.setting_cards import (
    SettingsComboBox, SettingsGroup, SettingsNameComboBox, page_layout, setting_hint,
)
from settings_window.widgets import FluentContextLineEdit, JsonCodeEdit


def _tool_button(parent, icon, text, callback):
    button = ToolButton(icon, parent)
    button.setFixedSize(36, 36)
    button.setAccessibleName(text)
    button.setToolTip(text)
    button.clicked.connect(callback)
    return button


def _token_edit(parent, placeholder):
    token = PasswordLineEdit(parent)
    token.setContextMenuPolicy(Qt.ContextMenuPolicy.DefaultContextMenu)
    token.setPlaceholderText(placeholder)
    token.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    token.setFixedHeight(36)
    reveal = token.viewButton
    reveal.setAccessibleName(_tr("SettingsWindow.ai_status_reveal_token"))
    reveal.setToolTip(reveal.accessibleName())
    reveal.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    reveal.pressed.connect(lambda: token.setPasswordVisible(True))
    reveal.released.connect(lambda: token.setPasswordVisible(False))
    return token


class ChatIntegrationPageMixin:

    def _build_chat_integration_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("chatIntegrationPage")
        guide = PushButton(FluentIcon.INFO, _tr("SettingsWindow.chat_integration_open_guide"), page)
        guide.setFixedHeight(36)
        guide.clicked.connect(self._open_chat_integration_guide)
        layout = page_layout(
            page, _tr("SettingsWindow.chat_integration_title"), _tr("SettingsWindow.chat_integration_subtitle"),
            accent="#14b8a6", name="ChatIntegration", header_action=guide,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self._build_chat_receiver(layout)
        self._build_chat_quick_setup(layout)
        self._build_napcat_connection(layout)
        self._build_chat_notifications(layout)
        self._build_napcat_replies(layout)
        self._build_napcat_records(layout)

        save = self._chat_integration_save_btn = PrimaryPushButton(
            FluentIcon.SAVE, _tr("SettingsWindow.chat_integration_save"), page,
        )
        save.setFixedHeight(36)
        save.setShortcut(QKeySequence.StandardKey.Save)
        save.setToolTip(save.shortcut().toString(QKeySequence.SequenceFormat.NativeText))
        save.clicked.connect(lambda: self._save_chat_integration_config(show_info=True, emit_update=True))
        layout.addWidget(save)

        self._chat_integration_port_input.textChanged.connect(self._update_chat_integration_quick_setup)
        self._chat_integration_token_input.textChanged.connect(self._update_chat_integration_quick_setup)
        if self._cfg:
            self._load_chat_integration_config()
        else:
            self._update_chat_integration_quick_setup()
        self._style_chat_integration_page()
        self._connect_theme_changed(self._style_chat_integration_page)
        return page

    def _build_chat_receiver(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.chat_integration_http"), FluentIcon.CONNECT)
        self._chat_integration_enabled = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.chat_integration_enabled"), self._chat_integration_enabled,
            _tr("SettingsWindow.chat_integration_hint"),
        )
        group.divider()
        endpoint = self._chat_integration_endpoint_input = FluentContextLineEdit(group.body)
        endpoint.setReadOnly(True)
        endpoint.setFixedHeight(36)
        endpoint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        copy = self._chat_integration_copy_endpoint_btn = _tool_button(
            group.body, FluentIcon.COPY, _tr("SettingsWindow.chat_integration_copy_endpoint"),
            self._copy_chat_integration_endpoint,
        )
        group.add_field(_tr("SettingsWindow.chat_integration_endpoint"), endpoint, action=copy)
        actions = QHBoxLayout()
        actions.setSpacing(12)
        hint = setting_hint(_tr("SettingsWindow.chat_integration_apply_hint"), group.body)
        actions.addWidget(hint, 1)
        test = self._chat_integration_test_btn = PushButton(
            FluentIcon.SEND, _tr("SettingsWindow.chat_integration_test"), group.body,
        )
        test.setAccessibleDescription(hint.text())
        test.setFixedHeight(36)
        test.clicked.connect(self._test_chat_integration)
        actions.addWidget(test)
        group.body_layout.addLayout(actions)

    def _build_chat_quick_setup(self, layout):
        group = self._chat_setup_group = SettingsGroup(
            layout, _tr("SettingsWindow.chat_integration_quick_setup"), FluentIcon.CODE, collapsible=True,
        )
        port = self._chat_integration_port_input = LineEdit(group.body)
        port.setFixedSize(128, 36)
        port.setValidator(QIntValidator(1024, 65535, port))
        port.setPlaceholderText("38473")
        group.add_row(_tr("SettingsWindow.chat_integration_port_number"), port, "1024–65535")
        group.divider()
        token = self._chat_integration_token_input = _token_edit(
            group.body, _tr("SettingsWindow.chat_integration_token_placeholder"),
        )
        actions = QWidget(group.body)
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        generate = self._chat_integration_generate_btn = _tool_button(
            actions, FluentIcon.SYNC, _tr("SettingsWindow.chat_integration_generate_token"),
            self._generate_chat_integration_token,
        )
        copy = self._chat_integration_copy_token_btn = _tool_button(
            actions, FluentIcon.COPY, _tr("SettingsWindow.chat_integration_copy_token"),
            self._copy_chat_integration_token,
        )
        row.addWidget(generate)
        row.addWidget(copy)
        group.add_field(_tr("SettingsWindow.chat_integration_token"), token, action=actions)

        preview = self._chat_integration_preview = JsonCodeEdit(group.body)
        preview.setReadOnly(True)
        preview.setTabChangesFocus(True)
        preview.setFixedHeight(190)
        preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        group.add_field(
            _tr("SettingsWindow.chat_integration_sample"), preview,
            _tr("SettingsWindow.chat_integration_sample_hint"),
        )
        copy_setup = self._chat_integration_copy_setup_btn = PushButton(
            FluentIcon.COPY, _tr("SettingsWindow.chat_integration_copy_setup"), group.body,
        )
        copy_setup.setFixedHeight(36)
        copy_setup.setAccessibleDescription(_tr("SettingsWindow.chat_integration_sample_hint"))
        copy_setup.clicked.connect(self._copy_chat_integration_setup)
        group.body_layout.addWidget(copy_setup)

    def _build_napcat_connection(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.napcat_title"), FluentIcon.CHAT)
        self._napcat_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.napcat_enabled"), self._napcat_enabled, _tr("SettingsWindow.napcat_desc"))
        group.divider()
        url = self._napcat_ws_url_input = LineEdit(group.body)
        url.setFixedHeight(36)
        url.setPlaceholderText("ws://127.0.0.1:3001")
        group.add_field(_tr("SettingsWindow.napcat_ws_url"), url)
        token = self._napcat_token_input = _token_edit(group.body, _tr("SettingsWindow.napcat_token_placeholder"))
        group.add_field(_tr("SettingsWindow.napcat_token"), token)
        self._napcat_status_label = setting_hint("", group.body)
        actions = QHBoxLayout()
        actions.addWidget(self._napcat_status_label, 1)
        test = self._napcat_test_btn = PushButton(FluentIcon.WIFI, _tr("SettingsWindow.napcat_test"), group.body)
        test.setFixedHeight(36)
        test.clicked.connect(self._test_napcat_connection)
        actions.addWidget(test)
        group.body_layout.addLayout(actions)
        url.textChanged.connect(self._napcat_status_label.clear)
        token.textChanged.connect(self._napcat_status_label.clear)

    def _build_chat_notifications(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.chat_integration_messages"), FluentIcon.RINGER)
        self._chat_integration_overlay_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.chat_integration_overlay_enabled"), self._chat_integration_overlay_enabled)
        self._chat_integration_include_context = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.chat_integration_include_context"), self._chat_integration_include_context,
            _tr("SettingsWindow.chat_integration_context_hint"),
        )

    def _build_napcat_replies(self, layout):
        group = self._napcat_reply_group = SettingsGroup(
            layout, _tr("SettingsWindow.napcat_replies"), FluentIcon.ROBOT, collapsible=True,
        )
        self._napcat_auto_reply_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.napcat_auto_reply_enabled"), self._napcat_auto_reply_enabled)
        self._napcat_reply_private = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.napcat_reply_private"), self._napcat_reply_private)
        self._napcat_reply_group_at_only = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.napcat_reply_group_at_only"), self._napcat_reply_group_at_only,
            _tr("SettingsWindow.napcat_at_hint"),
        )
        self._napcat_reply_mention_sender = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.napcat_reply_mention_sender"), self._napcat_reply_mention_sender)
        self._napcat_auto_reply_enabled.checkedChanged.connect(self._refresh_napcat_reply_summary)
        self._napcat_reply_group_at_only.checkedChanged.connect(self._refresh_napcat_reply_summary)
        self._refresh_napcat_reply_summary()

    def _refresh_napcat_reply_summary(self):
        if not self._napcat_auto_reply_enabled.isChecked():
            key = "ChatCommand.state_off"
        elif self._napcat_reply_group_at_only.isChecked():
            key = "SettingsWindow.napcat_reply_group_at_only"
        else:
            key = "SettingsWindow.napcat_at_hint"
        self._napcat_reply_group.setSummary(_tr(key))

    def _build_napcat_records(self, layout):
        group = self._napcat_record_group = SettingsGroup(
            layout, _tr("SettingsWindow.napcat_record_title"), FluentIcon.HISTORY, collapsible=True,
        )
        policy = self._napcat_save_policy_combo = SettingsNameComboBox(group.body)
        for key, choice in (("all", "all"), ("private", "private_only"), ("overlay", "overlay_only")):
            policy.addItem(_tr(f"SettingsWindow.napcat_save_policy_{key}"), userData=choice)
        group.add_field(_tr("SettingsWindow.napcat_save_policy"), policy, _tr("SettingsWindow.napcat_retention_hint"))
        policy.currentTextChanged.connect(group.setSummary)
        group.setSummary(policy.currentText())
        self._napcat_group_retention_mode_combo, self._napcat_group_retention_days_spin = (
            self._build_napcat_retention_row(group, "group", self._napcat_delete_group_records)
        )
        self._napcat_private_retention_mode_combo, self._napcat_private_retention_days_spin = (
            self._build_napcat_retention_row(group, "private", self._napcat_delete_private_records)
        )

    def _build_napcat_retention_row(self, group, kind, on_delete):
        group.divider()
        label = _tr(f"SettingsWindow.napcat_{kind}_retention")
        mode = SettingsComboBox(group.body)
        mode.setFixedHeight(36)
        mode.addItem(_tr("SettingsWindow.napcat_retention_auto"), userData="auto")
        mode.addItem(_tr("SettingsWindow.napcat_retention_manual"), userData="manual")
        days = SpinBox(group.body)
        days.setFixedSize(126, 36)
        days.setRange(1, 3650)
        days.setCustomFocusedBorderColor("#54595f", "#c2c6cb")
        days.setAccessibleName(f"{label} ({_tr('SettingsWindow.napcat_retention_days_unit')})")
        delete = _tool_button(group.body, FluentIcon.DELETE, _tr(f"SettingsWindow.napcat_delete_{kind}"), on_delete)
        actions = QWidget(group.body)
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(days)
        row.addWidget(setting_hint(_tr("SettingsWindow.napcat_retention_days_unit"), actions))
        row.addWidget(delete)
        mode.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        group.add_field(label, mode, action=actions)
        mode.currentIndexChanged.connect(lambda: days.setEnabled(mode.currentData() == "auto"))
        return mode, days

    def _chat_integration_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_chat_integration_enabled",
                "_chat_integration_overlay_enabled",
                "_chat_integration_include_context",
                "_chat_integration_endpoint_input",
                "_chat_integration_port_input",
                "_chat_integration_token_input",
                "_chat_integration_preview",
            )
        )

    def _style_chat_integration_page(self):
        dark = isDarkTheme()
        readonly = f"""
            QLineEdit, QPlainTextEdit {{
                color: {"#e8e8e8" if dark else "#1f2328"};
                background: {"#242424" if dark else "#f8f8f8"};
                border: 1px solid {"#505050" if dark else "#d0d0d0"};
                border-radius: 6px;
            }}
            QLineEdit {{ padding: 0 10px; }}
            QLineEdit:focus, QPlainTextEdit:focus {{ border-color: {"#c2c6cb" if dark else "#54595f"}; }}
            {_fluent_scrollbar_qss(dark=dark)}
        """
        self._chat_integration_endpoint_input.setStyleSheet(readonly)
        self._chat_integration_preview.setStyleSheet(readonly)
        self._refresh_json_code_edit_theme(self._chat_integration_preview)

    def _chat_integration_endpoint_url(self) -> str:
        if self._chat_integration_widgets_ready():
            port = clamp_int(self._chat_integration_port_input.text(), 1024, 65535, 38473)
        elif self._cfg:
            port = clamp_int(self._cfg.get("chat_integration_port", 38473), 1024, 65535, 38473)
        else:
            port = 38473
        return f"http://127.0.0.1:{port}/chat-events"

    def _chat_integration_sample_event(self) -> dict:
        return {
            "platform": "qq",
            "thread_id": "default",
            "thread_name": "BandoriPet",
            "sender_name": _tr("SettingsWindow.chat_integration_sample_sender"),
            "text": _tr("SettingsWindow.chat_integration_sample_text"),
        }

    def _chat_integration_setup_text(self, *, masked=False) -> str:
        endpoint = self._chat_integration_endpoint_url()
        token = self._chat_integration_token_input.text().strip() if self._chat_integration_widgets_ready() else ""
        headers = "Content-Type: application/json"
        payload = self._chat_integration_sample_event()
        query = urllib.parse.urlencode(payload)
        if token:
            headers += f"\nAuthorization: Bearer {'••••••' if masked else token}"
            query += "&token=" + ("••••••" if masked else urllib.parse.quote(token, safe=""))
        return "\n".join([
            f"POST {endpoint}",
            headers,
            "",
            json.dumps(payload, ensure_ascii=False, indent=2),
            "",
            f"GET {endpoint}?{query}",
            "",
            _tr("SettingsWindow.chat_integration_fields"),
        ])

    def _update_chat_integration_quick_setup(self, *_args):
        if not self._chat_integration_widgets_ready():
            return
        endpoint = self._chat_integration_endpoint_url()
        self._chat_integration_endpoint_input.setText(endpoint)
        self._chat_integration_endpoint_input.setCursorPosition(0)
        self._chat_integration_endpoint_input.setToolTip(endpoint)
        self._chat_integration_preview.setPlainText(self._chat_integration_setup_text(masked=True))
        state = ("SettingsWindow.chat_integration_token_set" if self._chat_integration_token_input.text().strip()
                 else "SettingsWindow.chat_integration_token_auto")
        self._chat_setup_group.setSummary(
            f"{_tr('SettingsWindow.chat_integration_port_number')} {QUrl(endpoint).port()}  ·  "
            + _tr(state)
        )

    def _copy_chat_integration_endpoint(self):
        if not self._chat_integration_widgets_ready():
            return
        QApplication.clipboard().setText(self._chat_integration_endpoint_url())
        InfoBar.success(
            _tr("SettingsWindow.chat_integration_endpoint_copied_title", default="已复制"),
            _tr("SettingsWindow.chat_integration_endpoint_copied_content", default="聊天接入地址已复制。"),
            duration=1600,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _generate_chat_integration_token(self):
        if not self._chat_integration_widgets_ready():
            return
        self._chat_integration_token_input.setText(secrets.token_urlsafe(18))
        InfoBar.success(
            _tr("SettingsWindow.chat_integration_token_generated_title"),
            _tr("SettingsWindow.chat_integration_token_generated_content"),
            duration=2200,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _copy_chat_integration_token(self):
        if not self._chat_integration_widgets_ready():
            return
        token = self._chat_integration_token_input.text().strip()
        if not token:
            InfoBar.warning(
                _tr("SettingsWindow.chat_integration_token_empty_title"),
                _tr("SettingsWindow.chat_integration_token_empty_content"),
                duration=2200,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        QApplication.clipboard().setText(token)
        InfoBar.success(
            _tr("SettingsWindow.chat_integration_token_copied_title", default="已复制"),
            _tr("SettingsWindow.chat_integration_token_copied_content"),
            duration=1600,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _copy_chat_integration_setup(self):
        if not self._chat_integration_widgets_ready():
            return
        QApplication.clipboard().setText(self._chat_integration_setup_text())
        InfoBar.success(
            _tr("SettingsWindow.chat_integration_setup_copied_title", default="已复制"),
            _tr("SettingsWindow.chat_integration_setup_copied_content", default="接入信息已复制，可直接粘贴到聊天软件的 Webhook/HTTP 配置里。"),
            duration=2200,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _open_chat_integration_guide(self):
        path = os.path.join(app_base_dir(), "CHAT_INTEGRATION_GUIDE.md")
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    @config_action
    def _test_chat_integration(self):
        if not self._chat_integration_widgets_ready() or not self._chat_integration_test_btn.isEnabled():
            return
        was_enabled = self._chat_integration_enabled.isChecked()
        self._chat_integration_enabled.setChecked(True)
        button = self._chat_integration_test_btn
        button.setEnabled(False)
        # The save initializes a missing token. Snapshot its destination and
        # token together, before yielding control to the next form edit.
        saving = self._save_chat_integration_config(show_info=False, emit_update=True)
        endpoint = self._chat_integration_endpoint_url()
        token = self._chat_integration_token_input.text().strip()
        if not (yield saving):
            button.setEnabled(True)
            self._chat_integration_enabled.setChecked(was_enabled)
            return
        button.setText(_tr("SettingsWindow.napcat_status_connecting"))
        request = QNetworkRequest(QUrl(endpoint))
        request.setRawHeader(b"Content-Type", b"application/json")
        if token:
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("utf-8"))
        request.setTransferTimeout(2500)
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        QTimer.singleShot(350, button, lambda: self._send_chat_integration_test_request(request))

    def _send_chat_integration_test_request(self, request):
        data = json.dumps(self._chat_integration_sample_event(), ensure_ascii=False).encode("utf-8")
        client = QNetworkAccessManager(self._chat_integration_test_btn)
        client.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        client.finished.connect(self._chat_integration_test_finished)
        client.post(request, data)

    def _chat_integration_test_finished(self, reply):
        self._chat_integration_test_btn.setEnabled(True)
        self._chat_integration_test_btn.setText(_tr("SettingsWindow.chat_integration_test"))
        reply.manager().deleteLater()
        body = bytes(reply.read(4096)).decode("utf-8", errors="replace")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {}
        if reply.error() == QNetworkReply.NetworkError.NoError and isinstance(payload, dict) and payload.get("ok"):
            InfoBar.success(
                _tr("SettingsWindow.chat_integration_test_success_title"),
                _tr("SettingsWindow.chat_integration_test_success_content"),
                duration=2600,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        detail = str(payload.get("error") or "") if isinstance(payload, dict) else ""
        InfoBar.error(
            _tr("SettingsWindow.chat_integration_test_failed_title"),
            _tr("SettingsWindow.chat_integration_test_failed_content", error=detail or reply.errorString()),
            duration=4500,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _load_chat_integration_config(self):
        if not self._cfg or not self._chat_integration_widgets_ready():
            return
        self._chat_integration_enabled.setChecked(bool(self._cfg.get("chat_integration_enabled", False)))
        self._chat_integration_overlay_enabled.setChecked(bool(self._cfg.get("chat_integration_overlay_enabled", True)))
        self._chat_integration_include_context.setChecked(bool(self._cfg.get("chat_integration_include_context", True)))
        self._chat_integration_port_input.setText(str(clamp_int(self._cfg.get("chat_integration_port", 38473), 1024, 65535, 38473)))
        self._chat_integration_token_input.setText(str(self._cfg.get("chat_integration_token", "") or ""))
        self._load_napcat_config()
        self._update_chat_integration_quick_setup()

    def _chat_integration_settings_data(self) -> dict:
        if not self._cfg:
            return {}
        data = {
            "chat_integration_enabled": self._cfg.get("chat_integration_enabled", False),
            "chat_integration_overlay_enabled": self._cfg.get("chat_integration_overlay_enabled", True),
            "chat_integration_include_context": self._cfg.get("chat_integration_include_context", True),
            "chat_integration_port": clamp_int(self._cfg.get("chat_integration_port", 38473), 1024, 65535, 38473),
            "chat_integration_token": self._cfg.get("chat_integration_token", ""),
        }
        data.update(self._napcat_settings_data())
        return data

    @config_action
    def _save_chat_integration_config(self, show_info: bool = True, emit_update: bool = False) -> bool:
        if not self._cfg or not self._chat_integration_widgets_ready():
            return True
        deferred = self._config_save_deferred()
        previous = {} if deferred else self._chat_integration_settings_data()
        enabled = self._chat_integration_enabled.isChecked()
        original = self._chat_integration_token_input.text()
        token = original.strip()
        if enabled and not token:
            # Never persist an enabled port without a token: an unauthenticated
            # loopback port can be driven by any local process or web page.
            token = secrets.token_urlsafe(18)
            self._chat_integration_token_input.setText(token)
        self._cfg.set("chat_integration_enabled", enabled)
        self._cfg.set("chat_integration_overlay_enabled", self._chat_integration_overlay_enabled.isChecked())
        self._cfg.set("chat_integration_include_context", self._chat_integration_include_context.isChecked())
        self._cfg.set("chat_integration_port", clamp_int(self._chat_integration_port_input.text(), 1024, 65535, 38473))
        self._cfg.set("chat_integration_token", token)
        self._save_napcat_into_cfg()
        try:
            if not deferred:
                yield commit_settings(self)
        except Exception as exc:
            # Avoid enabling a rejected listener during a later, unrelated save.
            for key, value in previous.items():
                self._cfg.set(key, value)
            self._chat_integration_token_input.setText(original)
            InfoBar.error(
                _tr("SettingsWindow.chat_integration_failed_title", default="保存失败"),
                str(exc),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False
        if emit_update:
            self.settings_changed.emit(SavedValues(self._chat_integration_settings_data()))
        if show_info:
            InfoBar.success(
                _tr("SettingsWindow.chat_integration_saved_title", default="已保存"),
                _tr("SettingsWindow.chat_integration_saved_content", default="聊天接入配置已保存。"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
        return True

    def _set_combo_by_data(self, combo, value):
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(0)

    def _napcat_delete_group_records(self):
        self._napcat_delete_records(
            "group",
            _tr("SettingsWindow.napcat_delete_group_confirm_title", default="删除群聊记录"),
            _tr("SettingsWindow.napcat_delete_group_confirm_content"),
        )

    def _napcat_delete_private_records(self):
        self._napcat_delete_records(
            "private",
            _tr("SettingsWindow.napcat_delete_private_confirm_title", default="删除私聊记录"),
            _tr("SettingsWindow.napcat_delete_private_confirm_content"),
        )

    def _napcat_delete_records(self, chat_type: str, title: str, content: str):
        reply = QMessageBox.warning(
            self,
            title,
            content,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            db = DatabaseManager()
            try:
                result = db.delete_external_chat(chat_type=chat_type)
            finally:
                db.close()
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.napcat_delete_failed_title", default="删除失败"),
                str(exc),
                duration=3500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        InfoBar.success(
            _tr("SettingsWindow.napcat_delete_done_title", default="已删除"),
            _tr(
                "SettingsWindow.napcat_delete_done_content",
                default="已删除 {count} 条记录。",
                count=int(result.get("deleted_messages", 0) if isinstance(result, dict) else 0),
            ),
            duration=2600,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _napcat_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_napcat_enabled",
                "_napcat_ws_url_input",
                "_napcat_token_input",
                "_napcat_auto_reply_enabled",
                "_napcat_reply_private",
                "_napcat_reply_group_at_only",
                "_napcat_reply_mention_sender",
                "_napcat_save_policy_combo",
                "_napcat_group_retention_mode_combo",
                "_napcat_group_retention_days_spin",
                "_napcat_private_retention_mode_combo",
                "_napcat_private_retention_days_spin",
            )
        )

    def _load_napcat_config(self):
        if not self._cfg or not self._napcat_widgets_ready():
            return
        self._napcat_enabled.setChecked(bool(self._cfg.get("napcat_enabled", False)))
        self._napcat_ws_url_input.setText(str(self._cfg.get("napcat_ws_url", "ws://127.0.0.1:3001") or ""))
        self._napcat_token_input.setText(str(self._cfg.get("napcat_access_token", "") or ""))
        self._napcat_auto_reply_enabled.setChecked(bool(self._cfg.get("napcat_auto_reply_enabled", False)))
        self._napcat_reply_private.setChecked(bool(self._cfg.get("napcat_reply_private", True)))
        self._napcat_reply_group_at_only.setChecked(bool(self._cfg.get("napcat_reply_group_at_only", True)))
        self._napcat_reply_mention_sender.setChecked(bool(self._cfg.get("napcat_reply_mention_sender", True)))
        self._set_combo_by_data(self._napcat_save_policy_combo, str(self._cfg.get("napcat_save_policy", "all") or "all"))
        self._set_combo_by_data(self._napcat_group_retention_mode_combo, str(self._cfg.get("napcat_group_retention_mode", "manual") or "manual"))
        self._napcat_group_retention_days_spin.setValue(clamp_int(self._cfg.get("napcat_group_retention_days", 7), 1, 3650, 7))
        self._set_combo_by_data(self._napcat_private_retention_mode_combo, str(self._cfg.get("napcat_private_retention_mode", "manual") or "manual"))
        self._napcat_private_retention_days_spin.setValue(clamp_int(self._cfg.get("napcat_private_retention_days", 30), 1, 3650, 7))
        self._napcat_group_retention_days_spin.setEnabled(
            (self._napcat_group_retention_mode_combo.itemData(self._napcat_group_retention_mode_combo.currentIndex()) or "") == "auto"
        )
        self._napcat_private_retention_days_spin.setEnabled(
            (self._napcat_private_retention_mode_combo.itemData(self._napcat_private_retention_mode_combo.currentIndex()) or "") == "auto"
        )

    def _napcat_settings_data(self) -> dict:
        if not self._cfg:
            return {}
        return {
            "napcat_enabled": self._cfg.get("napcat_enabled", False),
            "napcat_ws_url": self._cfg.get("napcat_ws_url", "ws://127.0.0.1:3001"),
            "napcat_access_token": self._cfg.get("napcat_access_token", ""),
            "napcat_auto_reply_enabled": self._cfg.get("napcat_auto_reply_enabled", False),
            "napcat_reply_private": self._cfg.get("napcat_reply_private", True),
            "napcat_reply_group_at_only": self._cfg.get("napcat_reply_group_at_only", True),
            "napcat_reply_mention_sender": self._cfg.get("napcat_reply_mention_sender", True),
            "napcat_reply_character": self._cfg.get("napcat_reply_character", ""),
            "napcat_save_policy": self._cfg.get("napcat_save_policy", "all"),
            "napcat_group_retention_mode": self._cfg.get("napcat_group_retention_mode", "manual"),
            "napcat_group_retention_days": self._cfg.get("napcat_group_retention_days", 7),
            "napcat_private_retention_mode": self._cfg.get("napcat_private_retention_mode", "manual"),
            "napcat_private_retention_days": self._cfg.get("napcat_private_retention_days", 30),
        }

    def _save_napcat_into_cfg(self):
        if not self._cfg or not self._napcat_widgets_ready():
            return
        self._cfg.set("napcat_enabled", self._napcat_enabled.isChecked())
        self._cfg.set("napcat_ws_url", self._napcat_ws_url_input.text().strip())
        self._cfg.set("napcat_access_token", self._napcat_token_input.text().strip())
        self._cfg.set("napcat_auto_reply_enabled", self._napcat_auto_reply_enabled.isChecked())
        self._cfg.set("napcat_reply_private", self._napcat_reply_private.isChecked())
        self._cfg.set("napcat_reply_group_at_only", self._napcat_reply_group_at_only.isChecked())
        self._cfg.set("napcat_reply_mention_sender", self._napcat_reply_mention_sender.isChecked())
        self._cfg.set("napcat_save_policy", self._napcat_save_policy_combo.itemData(self._napcat_save_policy_combo.currentIndex()) or "all")
        self._cfg.set("napcat_group_retention_mode", self._napcat_group_retention_mode_combo.itemData(self._napcat_group_retention_mode_combo.currentIndex()) or "manual")
        self._cfg.set("napcat_group_retention_days", clamp_int(self._napcat_group_retention_days_spin.value(), 1, 3650, 7))
        self._cfg.set("napcat_private_retention_mode", self._napcat_private_retention_mode_combo.itemData(self._napcat_private_retention_mode_combo.currentIndex()) or "manual")
        self._cfg.set("napcat_private_retention_days", clamp_int(self._napcat_private_retention_days_spin.value(), 1, 3650, 7))

    def _test_napcat_connection(self):
        if not self._napcat_widgets_ready():
            return
        from PySide6.QtWebSockets import QWebSocket

        ws_url = self._napcat_ws_url_input.text().strip()
        if not ws_url:
            InfoBar.warning(
                _tr("SettingsWindow.napcat_test_empty_title", default="缺少地址"),
                _tr("SettingsWindow.napcat_test_empty_content", default="请先填写 NapCat WebSocket 地址。"),
                duration=2200,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        token = self._napcat_token_input.text().strip()
        self._napcat_status_label.setText(_tr("SettingsWindow.napcat_status_connecting", default="连接中…"))

        self._napcat_test_btn.setEnabled(False)
        socket = QWebSocket(parent=self._napcat_test_btn)
        timer = QTimer(socket)
        timer.setSingleShot(True)
        timer.setInterval(4000)
        state = {"done": False}

        def finish(ok: bool, detail: str = ""):
            if state["done"]:
                return
            state["done"] = True
            timer.stop()
            try:
                socket.close()
            except RuntimeError:
                pass
            socket.deleteLater()
            self._napcat_test_btn.setEnabled(True)
            if (ws_url != self._napcat_ws_url_input.text().strip()
                    or token != self._napcat_token_input.text().strip()):
                return
            if ok:
                self._napcat_status_label.setText(_tr("SettingsWindow.napcat_status_connected"))
                InfoBar.success(
                    _tr("SettingsWindow.napcat_test_success_title", default="连接成功"),
                    _tr("SettingsWindow.napcat_test_success_content", default="已成功连接到 NapCat WebSocket 服务器。"),
                    duration=2600,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )
            else:
                if token:
                    detail = detail.replace(urllib.parse.quote(token, safe=""), "••••••").replace(token, "••••••")
                self._napcat_status_label.setText(_tr("SettingsWindow.napcat_status_failed", default="连接失败 ✗"))
                InfoBar.error(
                    _tr("SettingsWindow.napcat_test_failed_title", default="连接失败"),
                    _tr(
                        "SettingsWindow.napcat_test_failed_content",
                        default="无法连接到 NapCat。请确认已在 NapCat 开启 WebSocket 服务器、地址和 Token 正确。{error}",
                        error=detail,
                    ),
                    duration=4500,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )

        url = QUrl(ws_url)
        if token:
            query = url.query(QUrl.ComponentFormattingOption.FullyEncoded)
            token_param = "access_token=" + urllib.parse.quote(token, safe="")
            url.setQuery(f"{query}&{token_param}" if query else token_param)
        request = QNetworkRequest(url)
        if token:
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("utf-8"))
        socket.connected.connect(lambda: finish(True))
        socket.errorOccurred.connect(lambda _err: finish(False, socket.errorString()))
        timer.timeout.connect(lambda: finish(False, _tr("SettingsWindow.napcat_status_timeout", default="超时")))
        timer.start()
        socket.open(request)
