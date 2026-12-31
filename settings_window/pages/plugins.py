import html
import json
import re
from functools import partial

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QColorDialog, QFileDialog, QGridLayout, QHBoxLayout, QInputDialog, QMessageBox,
    QSizePolicy, QVBoxLayout, QWidget,
)

from plugin_system.paths import plugin_paths
from settings_window.constants import (
    BodyLabel, CardWidget, FluentIcon, LineEdit, PushButton, SpinBox, StrongBodyLabel,
    SwitchButton, _tr, isValid,
)
from settings_window.setting_cards import (
    SettingsGroup, SettingsNameComboBox, _label_control, page_layout, setting_hint,
)


def _pretty_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _plugin_button(parent, icon, label, callback):
    button = PushButton(icon, _tr(f"SettingsWindow.plugins_{label}"), parent)
    button.setFixedHeight(36)
    button.clicked.connect(lambda: callback())
    return button


def _wrapped(text):
    # QLabel's word wrap alone clips names without spaces, such as module IDs.
    return re.sub(r"(\S{12})(?=\S)", r"\1" + "\u200b", text)


def _plugin_label(parent, text, *, strong=False):
    label = (StrongBodyLabel if strong else BodyLabel)(parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(_wrapped(text) if len(text) > 16 else text)
    if label.text() != text:
        label.setAccessibleName(text)
    return label


class _PluginHeading(QObject):
    """Keep the switch accessible even when a plugin supplies a very long name."""

    def __init__(self, card, title):
        label = card.findChild(StrongBodyLabel)
        super().__init__(label)
        label.setAccessibleName(title)
        label.setWordWrap(False)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        label.installEventFilter(self)

    def eventFilter(self, label, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Resize, QEvent.Type.FontChange):
            title = label.accessibleName()
            text = label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, label.width())
            label.setText(text)
            label.setToolTip(f"<qt>{html.escape(title)}</qt>" if text != title else "")
        return False


def _runtime(language, execution):
    mode = _tr(f"SettingsWindow.plugins_{execution}", default=execution)
    return " ".join(filter(None, (language.capitalize(), mode)))


def _scan_summary(report):
    if not report:
        return _tr("SettingsWindow.plugins_no_report")
    risk = str(report.get("risk") or "info")
    signature = str(report.get("signature", {}).get("status") or "unsigned")
    return "  ·  ".join((
        _tr(f"SettingsWindow.plugins_risk_{risk}", default=risk),
        _tr(f"SettingsWindow.plugins_signature_{signature}", default=signature),
    ))


class PluginManagementPageMixin:
    """Plugin manager and renderer for versioned declarative plugin UI."""

    def _build_plugins_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("pluginsPage")
        refresh = _plugin_button(page, FluentIcon.SYNC, "refresh", self._refresh_plugins_page)
        layout = page_layout(
            page, _tr("SettingsWindow.plugins_title"), _tr("SettingsWindow.plugins_subtitle"),
            accent="#7c3aed", name="Plugins", header_action=refresh,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        install = SettingsGroup(
            layout, _tr("SettingsWindow.plugins_install"), FluentIcon.ADD_TO,
            summary=_tr("SettingsWindow.plugins_install_hint"),
        )
        sources = QHBoxLayout()
        sources.setSpacing(8)
        for icon, key, action in (
            (FluentIcon.ZIP_FOLDER, "file", self._plugin_install_file),
            (FluentIcon.FOLDER, "folder", self._plugin_install_folder),
            (FluentIcon.LINK, "url", self._plugin_install_url),
        ):
            button = _plugin_button(install.body, icon, "source_" + key, action)
            name = _tr("SettingsWindow.plugins_install_" + key)
            button.setToolTip(name)
            button.setAccessibleName(name)
            sources.addWidget(button, 1)
        install.body_layout.addLayout(sources)

        security = SettingsGroup(
            layout, _tr("SettingsWindow.plugins_security_title"), FluentIcon.CERTIFICATE,
            collapsible=True, summary=_tr("SettingsWindow.plugins_security_summary"),
        )
        security.toggle.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        security.body_layout.addWidget(_plugin_label(security.body, _tr("SettingsWindow.plugins_security_text")))
        security.body_layout.addWidget(setting_hint(_tr("SettingsWindow.plugins_native_warning"), security.body))

        self._plugins_status = _plugin_label(page, _tr("SettingsWindow.plugins_installed"), strong=True)
        self._plugins_status.pixelFontSize = 16
        layout.addWidget(self._plugins_status)
        self._plugins_hint = setting_hint("", page)
        self._plugins_hint.hide()
        layout.addWidget(self._plugins_hint)
        self._plugin_cards = {}
        self._plugins_list = QWidget(page)
        self._plugins_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._plugins_list_layout = QVBoxLayout(self._plugins_list)
        self._plugins_list_layout.setContentsMargins(0, 0, 0, 0)
        self._plugins_list_layout.setSpacing(10)
        layout.addWidget(self._plugins_list)

        self._plugin_declared_ui = QWidget(page)
        self._plugin_declared_ui.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._plugin_declared_ui_layout = QVBoxLayout(self._plugin_declared_ui)
        self._plugin_declared_ui_layout.setContentsMargins(0, 0, 0, 0)
        self._plugin_declared_ui_layout.setSpacing(10)
        layout.addWidget(self._plugin_declared_ui)
        self._plugin_declared_ui.hide()
        # Navigation already requests the list on every visit, including the first.
        return page

    def _plugin_bridge_or_error(self):
        if not isValid(self):
            return None
        bridge = getattr(self, "_plugin_bridge", None)
        connected = bridge is not None and bridge.connect()
        if not isValid(self) or bridge is not getattr(self, "_plugin_bridge", None):
            return None
        if not connected:
            self._plugins_hint.setText(_tr("SettingsWindow.plugins_supervisor_unavailable"))
            self._plugins_hint.show()
            return None
        return bridge

    @staticmethod
    def _clear_plugin_widgets(layout):
        while layout.count():
            widget = layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _plugin_admin(self, method: str, params, done):
        if getattr(self, "_plugin_action_pending", False):
            if method == "list":
                self._plugin_refresh_requested = True
            done(None)
            return
        self._plugin_action_pending = True
        bridge = self._plugin_bridge_or_error()
        if bridge is None:
            self._plugin_action_pending = False
            if isValid(self):
                done(None)
            return
        peer = bridge.peer

        def finish(result, error):
            if not isValid(self):
                return
            self._plugin_action_pending = False
            current = bridge is getattr(self, "_plugin_bridge", None) and bridge.peer is peer
            if not current or not bridge.available:
                self._plugins_hint.setText(_tr("SettingsWindow.plugins_supervisor_unavailable"))
                self._plugins_hint.show()
                done(None)
                return
            if error is not None:
                QMessageBox.critical(
                    self, _tr("SettingsWindow.plugins_error", default="插件操作失败"), str(error),
                )
            if isValid(self):
                done(result if error is None else None)
            if isValid(self) and getattr(self, "_plugin_refresh_requested", False) and not self._plugin_action_pending:
                self._refresh_plugins_page()

        try:
            bridge.request_async(f"component.plugins.{method}", params or {}, finish, timeout_ms=120_000)
        except (RuntimeError, OSError, TypeError, ValueError) as exc:
            finish(None, exc)

    def _plugin_applied(self, saved):
        if saved is not None:
            self._refresh_plugins_page()

    def _refresh_plugins_page(self):
        if not isValid(self) or not hasattr(self, "_plugins_list_layout"):
            return
        self._plugin_refresh_requested = False
        self._plugin_admin("list", {}, self._populate_plugins_page)

    def _populate_plugins_page(self, plugins):
        if plugins is None:
            return
        expanded = {key for key, card in self._plugin_cards.items() if card.toggle.isChecked()}
        self._clear_plugin_widgets(self._plugins_list_layout)
        self._plugin_cards.clear()
        self._plugins_status.setText(_tr("SettingsWindow.plugins_count", count=len(plugins)))
        self._plugins_hint.setText(_tr("SettingsWindow.plugins_manage_hint" if plugins else "SettingsWindow.plugins_empty"))
        self._plugins_hint.show()
        self._plugins_list.setVisible(bool(plugins))
        for item in plugins:
            plugin_id = str(item.get("id") or "")
            self._plugin_cards[plugin_id] = self._build_plugin_card(item, expanded=plugin_id in expanded)
        self._refresh_plugin_declared_ui()

    def _build_plugin_card(self, item: dict, *, expanded=False):
        active = item.get("active", {}) if isinstance(item.get("active"), dict) else {}
        manifest = active.get("manifest", {}) if isinstance(active.get("manifest"), dict) else {}
        scan = active.get("scan", {}) if isinstance(active.get("scan"), dict) else {}
        plugin_id = str(item.get("id") or "")
        name = str(manifest.get("name") or plugin_id)
        version = str(item.get("active_version") or "")
        execution = str(item.get("execution") or "managed")
        language = str(item.get("language") or "")
        summary = [version, _runtime(language, execution), _scan_summary(scan)]
        if item.get("pending_restart"):
            summary.insert(0, _tr("SettingsWindow.plugins_restart_required"))

        toggle = SwitchButton(self._plugins_list)
        toggle.setChecked(bool(item.get("enabled")))
        _label_control(toggle, name, plugin_id)
        toggle.checkedChanged.connect(lambda enabled: self._plugin_set_enabled(plugin_id, enabled, toggle))
        card = SettingsGroup(
            self._plugins_list_layout, name, FluentIcon.DEVELOPER_TOOLS,
            collapsible=True, expanded=expanded, header_action=toggle,
            summary="  ·  ".join(filter(None, summary)),
        )
        # QAbstractButton normally fixes its size from the unwrapped title.
        # Let the nested layout use the summary's actual height at this width.
        card.toggle.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        _PluginHeading(card, name)
        info = LineEdit(card.body)
        info.setReadOnly(True)
        info.setText(plugin_id)
        info.setCursorPosition(0)
        info.setToolTip(plugin_id)
        _label_control(info, "ID", plugin_id)
        card.body_layout.addWidget(info)

        grid = QGridLayout()
        grid.setSpacing(8)
        for index, (icon, key, callback, value) in enumerate((
            (FluentIcon.DOCUMENT, "report", self._show_plugin_report, scan),
            (FluentIcon.FINGERPRINT, "permissions", self._edit_plugin_permissions, item),
            (FluentIcon.UPDATE, "check_update", self._plugin_check_update, plugin_id),
            (FluentIcon.HISTORY, "rollback", self._plugin_rollback, plugin_id),
            (FluentIcon.FOLDER, "open_data", self._open_plugin_data, plugin_id),
            (FluentIcon.SCROLL, "open_log", self._open_plugin_log, plugin_id),
        )):
            button = _plugin_button(card.body, icon, key, partial(callback, value))
            if key == "check_update" and not manifest.get("update_url"):
                button.setEnabled(False)
                button.setToolTip(_tr("SettingsWindow.plugins_no_update"))
            if key == "rollback":
                previous = item.get("previous_version")
                button.setEnabled(bool(previous))
                button.setToolTip(str(previous) if previous else _tr("SettingsWindow.plugins_no_previous"))
            grid.addWidget(button, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        card.body_layout.addLayout(grid)
        card.divider()
        remove = _plugin_button(card.body, FluentIcon.DELETE, "uninstall", partial(self._plugin_uninstall, plugin_id))
        card.body_layout.addWidget(remove, 0, Qt.AlignmentFlag.AlignRight)
        return card

    def _plugin_install_file(self):
        path, _selected = QFileDialog.getOpenFileName(
            self,
            _tr("SettingsWindow.plugins_install_file", default="安装 .bdplugin"),
            "",
            "BandoriPet Plugin (*.bdplugin *.zip);;All Files (*)",
        )
        if path:
            self._stage_and_confirm("stage_local", {"path": path})

    def _plugin_install_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, _tr("SettingsWindow.plugins_install_folder", default="安装本地目录")
        )
        if path:
            self._stage_and_confirm("stage_local", {"path": path})

    def _plugin_install_url(self):
        url, ok = QInputDialog.getText(
            self,
            _tr("SettingsWindow.plugins_install_url", default="从 URL 安装"),
            _tr("SettingsWindow.plugins_url_prompt", default="公共 HTTP/HTTPS 插件地址："),
        )
        if not ok or not url.strip():
            return
        allow_http = False
        if url.strip().lower().startswith("http://"):
            answer = QMessageBox.warning(
                self,
                _tr("SettingsWindow.plugins_http_title", default="不安全传输"),
                _tr("SettingsWindow.plugins_http_text", default="HTTP 可能被篡改。仍要下载吗？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            allow_http = answer == QMessageBox.StandardButton.Yes
            if not allow_http:
                return
        self._stage_and_confirm("stage_url", {"url": url.strip(), "allow_insecure_http": allow_http})

    def _stage_and_confirm(self, method: str, params: dict):
        self._plugin_admin(method, params, self._confirm_preview)

    def _confirm_preview(self, preview):
        if not isinstance(preview, dict):
            return
        report = preview.get("report", {})
        manifest = preview.get("manifest", {})
        if report.get("blocked"):
            self._show_plugin_report(report)
            self._plugin_admin("cancel", {"token": preview.get("token", "")}, lambda _result: None)
            return
        signature = report.get("signature", {})
        warning = []
        if manifest.get("execution") == "native":
            warning.append(_tr(
                "SettingsWindow.plugins_native_warning",
                default="原生插件拥有完整宿主权限，启停和更新需要重启目标进程。",
            ))
        text = "\n".join([
            f"{manifest.get('name', manifest.get('id', ''))} {manifest.get('version', '')}",
            f"ID: {manifest.get('id', '')}",
            _runtime(manifest.get("language", ""), manifest.get("execution", "")),
            _scan_summary(report),
            *warning,
            "",
            _tr("SettingsWindow.plugins_permissions", default="权限") + ":\n" + _pretty_json(manifest.get("permissions", {})),
        ])
        if not self._confirm_plugin("confirm", text):
            self._plugin_admin("cancel", {"token": preview.get("token", "")}, lambda _result: None)
            return
        trust = False
        if str(signature.get("status", "")).startswith("valid") and not signature.get("trusted"):
            trust = self._confirm_plugin(
                "trust_publisher",
                f"{signature.get('publisher', '')}\n{signature.get('fingerprint', '')}",
            )
        self._plugin_admin("commit", {
            "token": preview.get("token", ""),
            "enable": True,
            "trust_publisher": trust,
        }, self._plugin_applied)

    def _confirm_plugin(self, title, text):
        # Plugin names and permissions must stay literal, including angle brackets.
        dialog = QMessageBox(self)
        dialog.setWindowTitle(_tr(f"SettingsWindow.plugins_{title}"))
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(text)
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        return dialog.exec() == QMessageBox.StandardButton.Yes

    def _plugin_set_enabled(self, plugin_id: str, enabled: bool, toggle=None):
        if toggle is not None:
            toggle.setEnabled(False)
        self._plugin_admin(
            "set_enabled", {"plugin_id": plugin_id, "enabled": enabled},
            partial(self._plugin_toggle_finished, enabled, toggle),
        )

    def _plugin_toggle_finished(self, enabled, toggle, saved):
        if toggle is not None and isValid(toggle):
            if saved is None:
                with QSignalBlocker(toggle):
                    toggle.setChecked(not enabled)
            toggle.setEnabled(True)
        if saved is not None:
            self._refresh_plugins_page()

    def _show_plugin_report(self, report: dict):
        findings = report.get("findings", []) if isinstance(report, dict) else []
        dialog = QMessageBox(self)
        dialog.setWindowTitle(_tr("SettingsWindow.plugins_report"))
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(_scan_summary(report))
        lines = []
        if report:
            lines.extend([
                _tr("SettingsWindow.plugins_scanner") + "  " + str(report.get("scanner_version", "")),
                f"SHA-256: {report.get('package_sha256', '')}",
            ])
        for finding in findings:
            lines.append(
                f"[{finding.get('severity', 'info').upper()}] {finding.get('rule', '')} "
                f"{finding.get('path', '')}:{finding.get('line', 0)}\n"
                f"{finding.get('message', '')}\n{finding.get('evidence', '')}\n"
                f"{finding.get('recommendation', '')}"
            )
        if lines:
            dialog.setDetailedText("\n\n".join(lines))
        dialog.exec()

    def _edit_plugin_permissions(self, item: dict):
        plugin_id = str(item.get("id", "") or "")
        if item.get("execution") == "native":
            QMessageBox.warning(
                self,
                _tr("SettingsWindow.plugins_native_permissions", default="原生插件权限"),
                _tr("SettingsWindow.plugins_native_permissions_text", default="原生插件始终拥有完整宿主权限；清单仅说明意图。"),
            )
            return
        current = item.get("granted_permissions", {})
        text, ok = QInputDialog.getMultiLineText(
            self,
            _tr("SettingsWindow.plugins_permissions", default="权限"),
            _tr("SettingsWindow.plugins_permissions_prompt", default="编辑已授予权限（不能超过清单声明）："),
            _pretty_json(current),
        )
        if not ok:
            return
        try:
            permissions = json.loads(text)
        except json.JSONDecodeError as exc:
            QMessageBox.critical(self, _tr("SettingsWindow.plugins_error", default="插件操作失败"), str(exc))
            return
        self._plugin_admin("set_permissions", {"plugin_id": plugin_id, "permissions": permissions}, self._plugin_applied)

    def _plugin_check_update(self, plugin_id: str):
        self._plugin_admin("check_update", {"plugin_id": plugin_id}, self._plugin_update_received)

    def _plugin_update_received(self, update):
        if not isinstance(update, dict):
            return
        if not update.get("update_available"):
            QMessageBox.information(self, _tr("SettingsWindow.plugins_check_update", default="检查更新"), _tr("SettingsWindow.plugins_up_to_date", default="当前已是最新版本。"))
            return
        answer = QMessageBox.question(
            self,
            _tr("SettingsWindow.plugins_update_available", default="发现插件更新"),
            f"{update.get('current_version', '')} → {update.get('latest_version', '')}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            package_url = str(update.get("package_url", "") or "")
            allow_http = False
            if package_url.lower().startswith("http://"):
                allow_http = QMessageBox.warning(
                    self,
                    _tr("SettingsWindow.plugins_http_title", default="不安全传输"),
                    _tr("SettingsWindow.plugins_http_text", default="HTTP 可能被篡改。仍要下载吗？"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) == QMessageBox.StandardButton.Yes
                if not allow_http:
                    return
            self._stage_and_confirm("stage_url", {
                "url": package_url,
                "sha256": update.get("sha256", ""),
                "allow_insecure_http": allow_http,
            })

    def _plugin_rollback(self, plugin_id: str):
        if self._confirm_plugin("rollback", plugin_id):
            self._plugin_admin("rollback", {"plugin_id": plugin_id}, self._plugin_applied)

    def _plugin_uninstall(self, plugin_id: str):
        answer = QMessageBox.question(
            self,
            _tr("SettingsWindow.plugins_uninstall", default="卸载"),
            _tr("SettingsWindow.plugins_uninstall_keep_data", default="卸载插件？默认保留插件数据。") + f"\n{plugin_id}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            delete_data = QMessageBox.question(
                self,
                _tr("SettingsWindow.plugins_delete_data", default="删除插件数据"),
                _tr("SettingsWindow.plugins_delete_data_text", default="同时永久删除此插件保存的数据吗？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes
            self._plugin_admin("uninstall", {"plugin_id": plugin_id, "delete_data": delete_data}, self._plugin_applied)

    def _open_plugin_data(self, plugin_id: str):
        path = plugin_paths().data / plugin_id
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _open_plugin_log(self, plugin_id: str):
        paths = plugin_paths()
        log_path = paths.logs / f"{plugin_id}.log"
        target = log_path if log_path.is_file() else paths.logs
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _refresh_plugin_declared_ui(self):
        if not isValid(self) or not hasattr(self, "_plugin_declared_ui_layout"):
            return
        if getattr(self, "_plugin_ui_pending", False):
            self._plugin_ui_changed = True
            return
        self._plugin_ui_changed = False
        self._plugin_ui_pending = True
        bridge = self._plugin_bridge_or_error()
        if bridge is None:
            self._plugin_ui_pending = False
            if isValid(self):
                self._populate_plugin_declared_ui([])
            return
        peer = bridge.peer

        def finish(contributions, error):
            if not isValid(self):
                return
            self._plugin_ui_pending = False
            if bridge is not getattr(self, "_plugin_bridge", None) or bridge.peer is not peer or not bridge.available:
                return
            if self._plugin_ui_changed:
                self._refresh_plugin_declared_ui()
                return
            if error is not None:
                self._plugins_hint.setText(_tr("SettingsWindow.plugins_error") + "  ·  " + str(error))
                self._plugins_hint.show()
                return
            self._populate_plugin_declared_ui(contributions or [])

        try:
            bridge.request_async(
                "component.contributions.list", {"kind": "ui", "location": "settings_page"}, finish, timeout_ms=2000,
            )
        except (RuntimeError, OSError, TypeError, ValueError) as exc:
            finish(None, exc)

    def _populate_plugin_declared_ui(self, contributions):
        self._clear_plugin_widgets(self._plugin_declared_ui_layout)
        native_loader = getattr(self, "_native_plugin_loader", None)
        native_widgets = (
            native_loader.create_widgets("settings_page", self._plugin_declared_ui)
            if native_loader is not None else []
        )
        if not contributions and not native_widgets:
            self._plugin_declared_ui.hide()
            return
        heading = _plugin_label(
            self._plugin_declared_ui, _tr("SettingsWindow.plugins_extension_settings"), strong=True,
        )
        heading.pixelFontSize = 16
        self._plugin_declared_ui_layout.addWidget(heading)
        for contribution in contributions:
            spec = contribution.get("spec", {})
            if not isinstance(spec, dict) or str(spec.get("schema_version") or 1) != "1":
                continue
            title = str(spec.get("title") or spec.get("label") or contribution.get("id") or "")
            card = SettingsGroup(
                self._plugin_declared_ui_layout, title, FluentIcon.SETTING,
                summary=_wrapped(str(spec.get("description") or "")),
            )
            _PluginHeading(card, title)
            children = spec.get("children", [])
            if not isinstance(children, list):
                continue
            for control in children:
                if isinstance(control, dict):
                    self._render_plugin_control(card.body_layout, card.body, contribution, control)
        for widget in native_widgets:
            self._plugin_declared_ui_layout.addWidget(widget)
        self._plugin_declared_ui.setVisible(self._plugin_declared_ui_layout.count() > 1)

    def _render_plugin_control(self, layout, parent, contribution: dict, control: dict):
        kind = str(control.get("type", "text") or "text").lower()
        control_id = str(control.get("id", "") or "")
        label = str(control.get("label", control_id) or control_id)
        if kind == "group":
            group = CardWidget(parent)
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(12, 10, 12, 10)
            group_layout.setSpacing(8)
            if label:
                group_layout.addWidget(_plugin_label(group, label, strong=True))
            if control.get("description"):
                group_layout.addWidget(setting_hint(_wrapped(str(control.get("description"))), group))
            children = control.get("children", [])
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        self._render_plugin_control(group_layout, group, contribution, child)
            layout.addWidget(group)
            return
        if kind == "text":
            layout.addWidget(_plugin_label(parent, str(control.get("text", label) or "")))
            return

        def changed(value):
            bridge = getattr(self, "_plugin_bridge", None)
            if bridge is not None:
                bridge.notify_event("ui.changed", {
                    "plugin_id": contribution.get("plugin_id", ""),
                    "component_id": contribution.get("id", ""),
                    "control_id": control_id,
                    "value": value,
                })

        if kind == "button":
            widget = PushButton(parent)
            text = widget.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, 235)
            widget.setText(text.replace("&", "&&"))
            widget.setAccessibleName(label)
            if text != label:
                widget.setToolTip(label)
            widget.clicked.connect(lambda: changed(control.get("value", True)))
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignLeft)
            return

        row = QVBoxLayout() if kind in ("select", "input") else QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(_plugin_label(parent, label), 1)
        if kind == "switch":
            widget = SwitchButton(parent)
            widget.setChecked(bool(control.get("value", False)))
            widget.checkedChanged.connect(changed)
        elif kind == "number":
            widget = SpinBox(parent)
            widget.setRange(int(control.get("min", -2147483648)), int(control.get("max", 2147483647)))
            widget.setValue(int(control.get("value", 0) or 0))
            widget.valueChanged.connect(changed)
        elif kind == "select":
            widget = SettingsNameComboBox(parent)
            options = control.get("options", []) if isinstance(control.get("options"), list) else []
            for option in options:
                if isinstance(option, dict):
                    widget.add_choice(str(option.get("label", option.get("value", ""))), option.get("value"))
                else:
                    widget.add_choice(str(option), option)
            current = control.get("value")
            for index in range(widget.count()):
                if widget.itemData(index) == current:
                    widget.setCurrentIndex(index)
                    break
            widget.currentIndexChanged.connect(lambda index: changed(widget.itemData(index)))
        elif kind == "file":
            widget = PushButton(_tr("SettingsWindow.plugins_choose_file", default="选择文件"), parent)

            def choose_file():
                path, _selected = QFileDialog.getOpenFileName(self, label)
                if path:
                    changed(path)

            widget.clicked.connect(choose_file)
        elif kind == "color":
            widget = PushButton(str(control.get("value", "#ffffff") or "#ffffff"), parent)

            def choose_color():
                color = QColorDialog.getColor(QColor(widget.text()), self, label)
                if color.isValid():
                    widget.setText(color.name())
                    changed(color.name())

            widget.clicked.connect(choose_color)
        else:
            widget = LineEdit(parent)
            widget.setText(str(control.get("value", "") or ""))
            widget.editingFinished.connect(lambda: changed(widget.text()))
        _label_control(widget, label, str(control.get("description") or ""))
        row.addWidget(widget)
        layout.addLayout(row)
