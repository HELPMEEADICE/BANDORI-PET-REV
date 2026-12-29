from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QSizePolicy, QWidget

from settings_window.constants import (
    APP_VERSION, PROJECT_LICENSE_URL, PROJECT_QQ_GROUP_URL, PROJECT_REPO_URL,
    FluentIcon, InfoBar, InfoBarPosition, PrimaryPushButton, PushButton,
    _app_icon_path, _tr, detect_update_channel, isDarkTheme,
)
from settings_window.setting_cards import AdaptiveRow, SettingsGroup, page_layout, setting_hint
from settings_window.workers import UpdateApplyWorker, UpdateCheckWorker, start_settings_worker


class _UpdateButton(PrimaryPushButton):
    """Keep the action legible when a localized release name is unusually long."""

    _caption = ""

    def setVersion(self, version=""):
        self._caption = _tr("SettingsWindow.update_apply_version", version=version) if version else ""
        self._fit_caption()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_caption()

    def _fit_caption(self):
        # The status line above always shows the full version.
        compact = self.fontMetrics().horizontalAdvance(self._caption) + 52 > self.width()
        text = _tr("SettingsWindow.update_apply") if compact or not self._caption else self._caption
        if text != self.text():
            self.setText(text)
        self.setToolTip(self._caption if compact else "")


class AboutPageMixin:
    def _build_about_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("aboutPage")
        logo = QLabel(page)
        logo.setPixmap(QIcon(_app_icon_path()).pixmap(48, 48))
        logo.setVisible(not logo.pixmap().isNull())
        layout = page_layout(
            page, _tr("SettingsWindow.about_title"), _tr("SettingsWindow.about_subtitle"),
            accent="#647b9f", name="About", header_action=logo,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        updates = SettingsGroup(
            layout, _tr("SettingsWindow.update_title"), FluentIcon.CLOUD_DOWNLOAD,
            summary=_tr("SettingsWindow.about_version", version=APP_VERSION),
        )
        # The page already aligns its contents to the top. A second alignment on
        # this card can reserve extra space when the version buttons stack.
        layout.setAlignment(updates, Qt.AlignmentFlag(0))
        self._update_status_label = setting_hint(
            _tr("SettingsWindow.update_idle", channel=self._update_channel_label(detect_update_channel())),
            updates.body,
        )
        self._update_status_label.pixelFontSize = 14
        self._update_detail_label = setting_hint(_tr("SettingsWindow.update_hint"), updates.body)
        self._update_detail_label.setObjectName("aboutUpdateDetail")
        self._update_detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        updates.body_layout.addWidget(self._update_status_label)
        updates.body_layout.addWidget(self._update_detail_label)
        actions = AdaptiveRow(updates.body, 464)
        self._check_update_btn = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.update_check"), actions)
        self._check_update_btn.clicked.connect(self._check_for_app_updates)
        self._apply_update_btn = _UpdateButton(FluentIcon.ACCEPT, _tr("SettingsWindow.update_apply"), actions)
        self._apply_update_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._apply_update_btn.setEnabled(False)
        self._apply_update_btn.clicked.connect(self._apply_pending_app_update)
        for button in (self._check_update_btn, self._apply_update_btn):
            button.setFixedHeight(36)
            actions.row.addWidget(button, 1)
        updates.body_layout.addWidget(actions)

        project = SettingsGroup(layout, _tr("SettingsWindow.about_project"), FluentIcon.GITHUB)
        project.body_layout.addWidget(setting_hint(_tr("SettingsWindow.about_desc"), project.body))
        community = setting_hint(_tr("SettingsWindow.about_qq_group", qq_group="1033517952"), project.body)
        community.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard,
        )
        project.body_layout.addWidget(community)
        links = AdaptiveRow(project.body, 542)
        for icon, key, url in (
            (FluentIcon.GITHUB, "repo", PROJECT_REPO_URL),
            (FluentIcon.CERTIFICATE, "license", PROJECT_LICENSE_URL),
            (FluentIcon.PEOPLE, "qq_group", PROJECT_QQ_GROUP_URL),
        ):
            button = PushButton(icon, _tr("SettingsWindow.about_open_" + key), links)
            button.setFixedHeight(36)
            button.setToolTip(url)
            button.clicked.connect(lambda checked=False, link=url: QDesktopServices.openUrl(QUrl(link)))
            links.row.addWidget(button)
        project.body_layout.addWidget(links)

        details = SettingsGroup(
            layout, _tr("SettingsWindow.about_details"), FluentIcon.INFO,
            collapsible=True, summary="GPLv3  ·  Live2D Cubism  ·  PySide6",
        )
        for key in ("license", "disclaimer", "tech"):
            details.body_layout.addWidget(setting_hint(_tr("SettingsWindow.about_" + key), details.body))
        link_label = self._about_links = setting_hint("", details.body)
        link_label.setTextFormat(Qt.TextFormat.RichText)
        link_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        link_label.setOpenExternalLinks(True)
        details.body_layout.addWidget(link_label)
        self._style_about_links()
        self._connect_theme_changed(self._style_about_links)
        return page

    def _style_about_links(self):
        # Qt's rich text links otherwise use the system palette, even in forced dark mode.
        color = "#8ac6ff" if isDarkTheme() else "#005aa6"
        content = _tr("SettingsWindow.about_links", repo=PROJECT_REPO_URL, license=PROJECT_LICENSE_URL)
        self._about_links.setText(f"<style>a {{ color: {color}; }}</style>{content}")

    def _update_channel_label(self, channel: str) -> str:
        return _tr(
            f"SettingsWindow.update_channel_{channel}",
            default=_tr("SettingsWindow.update_channel_unknown"),
        )

    def _check_for_app_updates(self):
        worker = getattr(self, "_update_check_worker", None)
        if worker is not None and worker.isRunning():
            return
        self._pending_update_info = None
        self._check_update_btn.setEnabled(False)
        self._apply_update_btn.setEnabled(False)
        self._apply_update_btn.setVersion()
        self._update_status_label.setText(_tr("SettingsWindow.update_checking"))
        self._update_detail_label.setText("")

        self._update_check_worker = UpdateCheckWorker(parent=self)
        self._update_check_worker.finished.connect(self._on_app_update_checked)
        self._update_check_worker.error.connect(self._on_app_update_check_error)
        start_settings_worker(self, self._update_check_worker)

    def _on_app_update_checked(self, info):
        self._update_check_worker = None
        self._check_update_btn.setEnabled(True)
        self._pending_update_info = info if info.can_update else None

        if info.update_available:
            latest = info.latest_version or info.summary
            self._update_status_label.setText(
                _tr("SettingsWindow.update_available", version=latest)
            )
            if info.can_update:
                self._apply_update_btn.setEnabled(True)
                self._apply_update_btn.setVersion(latest)
            else:
                self._apply_update_btn.setEnabled(False)
                self._apply_update_btn.setVersion()
        else:
            self._update_status_label.setText(_tr("SettingsWindow.update_none"))
            self._apply_update_btn.setEnabled(False)
            self._apply_update_btn.setVersion()

        self._update_detail_label.setText(self._format_update_detail(info))

    def _on_app_update_check_error(self, message: str):
        self._update_check_worker = None
        self._check_update_btn.setEnabled(True)
        self._apply_update_btn.setEnabled(False)
        self._update_status_label.setText(_tr("SettingsWindow.update_failed"))
        self._update_detail_label.setText(message)
        InfoBar.error(
            _tr("SettingsWindow.update_failed"),
            message,
            duration=5000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _format_update_detail(self, info) -> str:
        parts = []
        if info.channel:
            parts.append(
                _tr(
                    "SettingsWindow.update_channel_line",
                    channel=self._update_channel_label(info.channel),
                )
            )
        if info.asset_name:
            size = self._format_update_size(info.asset_size)
            parts.append(
                _tr(
                    "SettingsWindow.update_asset_line",
                    asset=info.asset_name,
                    size=size,
                )
            )
        detail = (info.detail or info.summary or "").strip()
        if detail:
            if len(detail) > 420:
                detail = detail[:420].rstrip() + "..."
            parts.append(detail)
        return "\n".join(parts) if parts else _tr("SettingsWindow.update_hint")

    @staticmethod
    def _format_update_size(size: int) -> str:
        if not size:
            return "-"
        value = float(size)
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
            value /= 1024
        return f"{size} B"

    def _apply_pending_app_update(self):
        info = getattr(self, "_pending_update_info", None)
        if info is None or not info.can_update:
            return
        worker = getattr(self, "_update_apply_worker", None)
        if worker is not None and worker.isRunning():
            return

        reply = QMessageBox.warning(
            self,
            _tr("SettingsWindow.update_confirm_title"),
            _tr("SettingsWindow.update_confirm_content"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._check_update_btn.setEnabled(False)
        self._apply_update_btn.setEnabled(False)
        self._update_status_label.setText(_tr("SettingsWindow.update_applying"))
        self._update_detail_label.setText("")

        self._update_apply_worker = UpdateApplyWorker(info, parent=self)
        self._update_apply_worker.finished.connect(self._on_app_update_applied)
        self._update_apply_worker.error.connect(self._on_app_update_apply_error)
        start_settings_worker(self, self._update_apply_worker)

    def _on_app_update_applied(self, result):
        self._update_apply_worker = None
        self._check_update_btn.setEnabled(True)
        self._apply_update_btn.setEnabled(False)
        self._update_status_label.setText(_tr("SettingsWindow.update_apply_success"))
        self._update_detail_label.setText(result.message)
        InfoBar.success(
            _tr("SettingsWindow.update_apply_success"),
            result.message,
            duration=5000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
        if result.exits_app:
            app = QApplication.instance()
            if app is not None:
                QTimer.singleShot(800, app.quit)

    def _on_app_update_apply_error(self, message: str):
        self._update_apply_worker = None
        self._check_update_btn.setEnabled(True)
        self._apply_update_btn.setEnabled(getattr(self, "_pending_update_info", None) is not None)
        self._update_status_label.setText(_tr("SettingsWindow.update_apply_failed"))
        self._update_detail_label.setText(message)
        InfoBar.error(
            _tr("SettingsWindow.update_apply_failed"),
            message,
            duration=7000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
