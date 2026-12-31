"""Offline voice input settings and a private, non-sending microphone test."""

from settings_window.transactions import SavedValues, commit_settings, config_action
from bandori_audio import asr_manager
from bandori_core.process_utils import clamp_int
from settings_window.constants import (
    BodyLabel, FluentContextTextEdit, FluentIcon, InfoBar, InfoBarPosition,
    PrimaryPushButton, ProgressBar, PushButton, QHBoxLayout, QSizePolicy,
    Qt, QTextCursor, QUrl, QVBoxLayout, QWidget, Signal, SpinBox,
    SwitchButton, TitleLabel, _fluent_scrollbar_qss, _tr,
    isDarkTheme,
)
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, setting_hint
from PySide6.QtCore import QSignalBlocker
from qfluentwidgets import HyperlinkLabel


class _ASRPage(QWidget):
    shown = Signal()
    hidden = Signal()

    def __init__(self):
        super().__init__()
        self._adaptive_rows = []

    def adaptive_row(self):
        row = QHBoxLayout()
        self._adaptive_rows.append(row)
        return row

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep the desktop form compact, but give translated fields a full
        # line in narrow panes without recreating controls or losing focus.
        direction = QHBoxLayout.Direction.TopToBottom if self.width() < 580 else QHBoxLayout.Direction.LeftToRight
        if not self._adaptive_rows or self._adaptive_rows[0].direction() == direction:
            return
        for row in self._adaptive_rows:
            row.setDirection(direction)
        self.updateGeometry()

    def showEvent(self, event):
        super().showEvent(event)
        self.shown.emit()

    def hideEvent(self, event):
        super().hideEvent(event)
        # Also covers the first-run wizard and a keep-alive settings window.
        self.hidden.emit()


class _DeviceCombo(SettingsComboBox):
    """A preferred device can be temporarily disconnected or still being queried."""

    availabilityChanged = Signal()

    def __init__(self, parent, key, builtins, query_type):
        super().__init__(parent)
        self._key = key
        self._builtins = builtins
        self._query_type = query_type
        self._devices = None
        self.query = None
        self.missing = False
        self.setAccessibleName(_tr(key))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(34)
        self.setMaxVisibleItems(6)
        self.currentIndexChanged.connect(self._selection_changed)

        self.refresh_button = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.asr_device_refresh"), parent)
        self.refresh_button.setAccessibleName(f"{self.refresh_button.text()} {_tr(key)}")
        self.refresh_button.clicked.connect(self.refresh)
        self.notice = setting_hint("", parent)
        self.notice.hide()

    def add_to(self, page, layout):
        row = page.adaptive_row()
        row.addWidget(BodyLabel(self.accessibleName(), self.parentWidget()))
        controls = QHBoxLayout()
        controls.addWidget(self, 1)
        controls.addWidget(self.refresh_button)
        row.addLayout(controls, 1)
        layout.addLayout(row)
        layout.addWidget(self.notice)

    def refresh(self):
        if self.query is not None:
            return
        self.notice.hide()
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText(_tr("SettingsWindow.asr_device_searching"))
        self.query = self._query_type(self)
        self.query.devices.connect(self.update_devices)
        self.query.error.connect(self._failed)
        self.query.finished.connect(self._finished)
        self.query.start()

    def update_devices(self, devices):
        self._devices = dict(devices)
        # A user can change the selection while the native query is running.
        self.load(self.currentData())
        self.notice.setText(_tr(f"{self._key}_none"))
        self.notice.setToolTip("")
        self.notice.setVisible(not devices)

    def _failed(self, message):
        self.update_devices([])
        self.notice.setText(_tr(f"{self._key}_failed"))
        self.notice.setToolTip(message)

    def _finished(self):
        self.query.deleteLater()
        self.query = None
        self.refresh_button.setText(_tr("SettingsWindow.asr_device_refresh"))
        self.refresh_button.setEnabled(True)

    def load(self, selected):
        if not isinstance(selected, str) or not selected:
            selected = next(iter(self._builtins))
        with QSignalBlocker(self):
            self._closeComboMenu()
            self.clear()
            for key, name in self._builtins.items():
                self.addItem(name, userData=key)
            for key, name in (self._devices or {}).items():
                # The Fluent menu resolves a click by its left-trimmed text.
                # A device can even be named like the localized default option.
                label = name.strip()
                suffix = 1
                while self.findText(label) >= 0:
                    suffix += 1
                    label = f"{name.strip()} ({suffix})"
                self.addItem(label, userData=key)
            if self.findData(selected) < 0:
                # Preserve this exact ID on Save or Apply. Never switch inputs implicitly.
                label = _tr("SettingsWindow.asr_device_searching" if self._devices is None
                            else f"{self._key}_unavailable")
                self.addItem(label, userData=selected)
                self.setItemEnabled(self.count() - 1, False)
            self.setCurrentIndex(self.findData(selected))
        self._selection_changed()

    def _selection_changed(self):
        selected = self.currentData()
        self.missing = selected not in self._builtins and selected not in (self._devices or {})
        self.setToolTip(selected if self.missing else self.currentText())
        self._fit_text()
        self.availabilityChanged.emit()

    @property
    def unavailable(self):
        # A saved device is still being resolved until its first query returns.
        return self.missing and self._devices is not None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_text()

    def _fit_text(self):
        # Shorten only the displayed value. The full name stays in the menu.
        name = self.currentText()
        self.setText(self.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, self.width() - 48))
        self.setAccessibleDescription(name)


class ASRPageMixin:
    def _build_asr_page(self):
        page = self._make_theme_widget(_ASRPage())
        self._asr_download_worker = None
        self._asr_test_session = None
        self._asr_model_attention = False
        page.setProperty("sectionAccent", "#06b6d4")
        page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        header = QHBoxLayout()
        title = TitleLabel(_tr("SettingsWindow.asr_title"), page)
        title.setWordWrap(True)
        header.addWidget(title, 1)
        save = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), page)
        save.clicked.connect(lambda: self._save_asr_config())
        header.addWidget(save)
        layout.addLayout(header)

        self._build_asr_input(page, layout)
        self._build_asr_model(page, layout)
        self._build_asr_options(layout)
        self._build_asr_test(page, layout)
        layout.addStretch()

        self._style_asr_result()
        self._connect_theme_changed(self._style_asr_result)
        self._load_asr_config()
        self._refresh_asr_device()
        page.shown.connect(self._refresh_asr_model)
        page.shown.connect(self._refresh_asr_device)
        for combo in (self._asr_device_combo, self._asr_microphone_combo):
            combo.availabilityChanged.connect(self._refresh_asr_model)
            page.shown.connect(combo.refresh)
        page.hidden.connect(self._cancel_asr_test)
        return page

    def _build_asr_input(self, page, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.asr_input_group"), FluentIcon.MICROPHONE,
            summary=_tr("SettingsWindow.asr_subtitle"),
        )
        settings, content = group.body, group.body_layout
        content.setSpacing(8)
        self._asr_enabled = SwitchButton(settings)
        group.add_row(_tr("SettingsWindow.asr_enabled"), self._asr_enabled)
        group.divider()
        self._asr_microphone_combo = _DeviceCombo(
            settings, "SettingsWindow.asr_microphone",
            {"default": _tr("SettingsWindow.asr_microphone_default")},
            asr_manager.ASRMicrophoneQuery,
        )
        self._asr_microphone_combo.add_to(page, content)
        self._asr_microphone_refresh_button = self._asr_microphone_combo.refresh_button
        self._asr_language = SettingsComboBox(settings)
        for code, key in (
            ("auto", "auto"), ("zh", "chinese"), ("en", "english"),
            ("ja", "japanese"), ("ko", "korean"), ("yue", "cantonese"),
        ):
            self._asr_language.addItem(_tr(f"SettingsWindow.asr_language_{key}"), userData=code)
        self._asr_language.setMaxVisibleItems(6)
        self._asr_language.setFixedHeight(34)
        group.add_row(_tr("SettingsWindow.asr_language"), self._asr_language)

    def _build_asr_model(self, page, layout):
        group = self._asr_model_group = SettingsGroup(
            layout, _tr("SettingsWindow.asr_model_group"), FluentIcon.CLOUD_DOWNLOAD, collapsible=True,
        )
        model, content = group.body, group.body_layout
        content.setSpacing(8)
        row = page.adaptive_row()
        row.addWidget(setting_hint("ModelScope  ·  FP32  ·  936 MB", model), 1)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(HyperlinkLabel(
            QUrl("https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE"),
            _tr("SettingsWindow.asr_model_license"), model,
        ))
        self._asr_download_button = PrimaryPushButton(FluentIcon.DOWNLOAD, "", model)
        self._asr_download_button.clicked.connect(self._toggle_asr_download)
        actions.addWidget(self._asr_download_button)
        row.addLayout(actions)
        content.addLayout(row)
        self._asr_device_combo = _DeviceCombo(
            model, "SettingsWindow.asr_device",
            {"auto": _tr("SettingsWindow.asr_device_auto"), "cpu": "CPU"},
            asr_manager.ASRDeviceQuery,
        )
        self._asr_device_combo.add_to(page, content)
        self._asr_refresh_button = self._asr_device_combo.refresh_button
        self._asr_device_notice = self._asr_device_combo.notice
        device = QHBoxLayout()
        device.setSpacing(12)
        self._asr_device_label = BodyLabel(model)
        self._asr_device = setting_hint("", model)
        self._asr_device.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        device.addWidget(self._asr_device_label)
        device.addWidget(self._asr_device, 1)
        content.addLayout(device)
        self._asr_progress = ProgressBar(model)
        self._asr_progress.hide()
        content.addWidget(self._asr_progress)
        self._asr_model_error = setting_hint("", model)
        self._asr_model_error.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._asr_model_error.setTextColor("#b42318", "#ffaaa4")
        self._asr_model_error.hide()
        content.addWidget(self._asr_model_error)

    def _build_asr_options(self, layout):
        group = self._asr_options_group = SettingsGroup(
            layout, _tr("SettingsWindow.asr_options_group"), FluentIcon.MIX_VOLUMES, collapsible=True,
        )
        self._asr_insert_mode = SettingsComboBox(group.body)
        for mode in ("append", "replace"):
            self._asr_insert_mode.addItem(_tr(f"SettingsWindow.asr_insert_{mode}"), userData=mode)
        self._asr_insert_mode.setMaxVisibleItems(2)
        self._asr_insert_mode.setFixedHeight(34)
        group.add_row(_tr("SettingsWindow.asr_insert_mode"), self._asr_insert_mode)
        self._asr_max_record_seconds = SpinBox(group.body)
        self._asr_max_record_seconds.setRange(3, 300)
        self._asr_max_record_seconds.setFixedSize(156, 34)
        group.add_row(_tr("SettingsWindow.asr_max_record_seconds"), self._asr_max_record_seconds)
        self._asr_streaming = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.asr_streaming"), self._asr_streaming, _tr("SettingsWindow.asr_streaming_hint"),
        )
        self._asr_auto_send = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.asr_auto_send"), self._asr_auto_send, _tr("SettingsWindow.asr_auto_send_hint"),
        )
        self._asr_insert_mode.currentIndexChanged.connect(self._refresh_asr_options)
        self._asr_max_record_seconds.valueChanged.connect(self._refresh_asr_options)
        self._asr_streaming.checkedChanged.connect(self._refresh_asr_options)
        self._asr_auto_send.checkedChanged.connect(self._refresh_asr_options)

    def _refresh_asr_options(self):
        def state(switch):
            return _tr("ChatCommand.state_on" if switch.isChecked() else "ChatCommand.state_off")

        self._asr_options_group.setSummary(_tr(
            "SettingsWindow.asr_options_summary", mode=self._asr_insert_mode.currentText(),
            seconds=self._asr_max_record_seconds.value(), streaming=state(self._asr_streaming),
            send=state(self._asr_auto_send),
        ))

    def _build_asr_test(self, page, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.asr_test_title"), FluentIcon.HEADPHONE)
        test, content = group.body, group.body_layout
        content.setSpacing(8)
        row = page.adaptive_row()
        self._asr_test_status = setting_hint("", test)
        row.addWidget(self._asr_test_status, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        self._asr_test_cancel = PushButton(_tr("ChatWindow.asr_cancel"), test)
        self._asr_test_cancel.clicked.connect(self._cancel_asr_test)
        self._asr_test_cancel.hide()
        actions.addWidget(self._asr_test_cancel)
        self._asr_test_button = PushButton(
            FluentIcon.MICROPHONE, _tr("SettingsWindow.asr_test_button_start"), test,
        )
        self._asr_test_button.clicked.connect(self._toggle_asr_test)
        actions.addWidget(self._asr_test_button)
        row.addLayout(actions)
        content.addLayout(row)
        self._asr_test_result = FluentContextTextEdit(test)
        self._asr_test_result.setAccessibleName(_tr("SettingsWindow.asr_test_title"))
        self._asr_test_result.setReadOnly(True)
        self._asr_test_result.setFixedHeight(68)
        content.addWidget(self._asr_test_result)

    def _style_asr_result(self):
        dark = isDarkTheme()
        self._asr_test_result.setStyleSheet(f"""
            QTextEdit {{
                background: {'#1e1e1e' if dark else '#fafafa'};
                color: {'#f0f0f0' if dark else '#141414'};
                border: 1px solid {'#505050' if dark else '#d0d0d0'};
                border-radius: 6px;
                padding: 6px 8px;
                font-size: 14px;
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """)

    def _asr_config_widgets_ready(self):
        return hasattr(self, "_asr_auto_send")

    def _load_asr_config(self):
        if not self._asr_config_widgets_ready():
            return
        cfg = self._cfg or {}
        self._asr_enabled.setChecked(cfg.get("asr_enabled") is True)
        self._asr_streaming.setChecked(cfg.get("asr_streaming", True) is True)
        self._asr_auto_send.setChecked(cfg.get("asr_auto_send") is True)
        for combo, key in ((self._asr_language, "asr_language"), (self._asr_insert_mode, "asr_insert_mode")):
            # Legacy automatic detection used an empty string.
            combo.setCurrentIndex(max(0, combo.findData(cfg.get(key))))
        self._asr_max_record_seconds.setValue(clamp_int(cfg.get("asr_max_record_seconds"), 3, 300, 60))
        self._asr_device_combo.load(cfg.get("asr_device"))
        self._asr_microphone_combo.load(cfg.get("asr_microphone"))
        self._refresh_asr_options()
        self._refresh_asr_model()

    def _current_asr_config(self):
        return {
            "asr_enabled": self._asr_enabled.isChecked(),
            "asr_device": self._asr_device_combo.currentData(),
            "asr_microphone": self._asr_microphone_combo.currentData(),
            "asr_language": self._asr_language.currentData(),
            "asr_insert_mode": self._asr_insert_mode.currentData(),
            "asr_streaming": self._asr_streaming.isChecked(),
            "asr_auto_send": self._asr_auto_send.isChecked(),
            "asr_max_record_seconds": self._asr_max_record_seconds.value(),
        }

    @config_action
    def _save_asr_config(self, show_info=True):
        if self._cfg is None or not self._asr_config_widgets_ready():
            return True
        config = self._current_asr_config()
        try:
            for key, value in config.items():
                self._cfg.set(key, value)
            if self._config_save_deferred():
                return True
            yield commit_settings(self)
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.asr_save_failed_title"), str(exc),
                duration=4000, position=InfoBarPosition.TOP, parent=self,
            )
            return False
        if show_info:
            self.settings_changed.emit(SavedValues(config))
            InfoBar.success(
                _tr("SettingsWindow.asr_saved_title"), _tr("SettingsWindow.asr_saved_content"),
                duration=2000, position=InfoBarPosition.TOP, parent=self,
            )
        return True

    def _refresh_asr_model(self):
        if self._asr_download_worker is not None or self._asr_test_session is not None:
            return
        ready = asr_manager.model_ready()
        status = _tr("SettingsWindow.asr_model_ready" if ready else "SettingsWindow.asr_model_missing")
        if self._asr_model_error.text():
            label = _tr("SettingsWindow.asr_model_retry")
        else:
            label = _tr("SettingsWindow.asr_model_repair" if ready else "SettingsWindow.asr_model_download")
        device = self._asr_device_combo
        selected = device.fontMetrics().elidedText(device.currentText(), Qt.TextElideMode.ElideRight, 240)
        summary = _tr("SettingsWindow.asr_model_failed") if self._asr_model_error.text() else status
        self._asr_model_group.setSummary(f"SenseVoice Small  ·  {summary}  ·  {selected}")
        # Open once per problem, so an unrelated refresh respects a manual collapse.
        attention = not ready or device.unavailable
        if attention and not self._asr_model_attention:
            self._asr_model_group.setExpanded(True)
        self._asr_model_attention = attention
        self._asr_download_button.setText(label)
        self._asr_download_button.setIcon(FluentIcon.SYNC if ready else FluentIcon.DOWNLOAD)
        self._asr_download_button.setEnabled(True)
        missing = [combo.currentText() for combo in (self._asr_device_combo, self._asr_microphone_combo)
                   if combo.missing]
        self._asr_test_button.setEnabled(ready and not missing)
        reason = "\n".join(missing) if ready else f"SenseVoice Small  ·  {status}"
        self._asr_test_button.setToolTip(reason)
        # QTextEdit's placeholder clips long translations. Keep the guidance
        # and unavailable-device messages in the wrapping status line.
        self._asr_test_status.setText(reason or _tr("SettingsWindow.asr_test_placeholder"))
        self._asr_test_button.setAccessibleDescription(self._asr_test_status.text())

    @property
    def _asr_device_query(self):
        return self._asr_device_combo.query

    @property
    def _asr_microphone_query(self):
        return self._asr_microphone_combo.query

    def _refresh_asr_device(self):
        if self._asr_test_session is None:
            self._show_asr_device(asr_manager.last_device())

    def _show_asr_device(self, name):
        self._asr_device_name = name
        recent = name and self._asr_test_session is None
        self._asr_device_label.setText(_tr(
            "SettingsWindow.asr_device_last" if recent else "SettingsWindow.asr_device_current",
        ))
        self._asr_device.setText(name or _tr("SettingsWindow.asr_device_pending"))

    def _toggle_asr_download(self):
        if self._asr_download_worker is not None:
            self._asr_download_button.setEnabled(False)
            self._asr_download_worker.cancel()
            return
        self._asr_test_button.setEnabled(False)
        self._asr_model_error.clear()
        self._asr_model_error.hide()
        self._asr_download_button.setText(_tr("ChatWindow.asr_cancel"))
        self._asr_download_button.setIcon(FluentIcon.CLOSE)
        self._asr_download_progress(0)
        self._asr_progress.show()
        worker = self._asr_download_worker = asr_manager.ASRDownloadWorker(self)
        worker.progress.connect(self._asr_download_progress)
        worker.error.connect(self._asr_download_error)
        worker.finished.connect(self._asr_download_finished)
        worker.start()

    def _asr_download_progress(self, percent):
        self._asr_progress.setValue(percent)
        self._asr_model_group.setSummary(f"SenseVoice Small  ·  936 MB  ·  {percent}%")

    def _asr_download_error(self, message):
        self._asr_model_error.setText(f"{_tr('SettingsWindow.asr_model_failed')}\n{message}")
        self._asr_model_error.show()
        self._asr_model_group.setExpanded(True)

    def _asr_download_finished(self):
        self._asr_download_worker.deleteLater()
        self._asr_download_worker = None
        self._asr_progress.hide()
        self._refresh_asr_model()

    def _toggle_asr_test(self):
        if self._asr_test_session is not None:
            self._asr_test_transcribing()
            self._asr_test_session.stop()
            return
        self._asr_download_button.setEnabled(False)
        self._asr_test_result.clear()
        self._asr_test_status.setText(_tr("ChatWindow.asr_preparing"))
        self._asr_test_button.setEnabled(False)
        self._asr_test_cancel.setEnabled(True)
        self._asr_test_cancel.show()
        session = self._asr_test_session = asr_manager.ASRTestSession(self)
        session.device.connect(self._show_asr_device)
        session.recording.connect(self._asr_test_recording)
        session.transcribing.connect(self._asr_test_transcribing)
        session.partial.connect(self._asr_test_text)
        session.transcribed.connect(self._asr_test_text)
        session.cancelled.connect(self._asr_test_result.clear)
        session.error.connect(self._asr_test_error)
        session.finished.connect(self._asr_test_finished)
        # Test the draft without saving or forwarding insertion / send options.
        session.start(
            self._asr_language.currentData(),
            self._asr_streaming.isChecked(),
            self._asr_max_record_seconds.value(),
            self._asr_device_combo.currentData(),
            self._asr_microphone_combo.currentData(),
        )

    def _asr_test_recording(self):
        self._asr_test_status.setText(_tr("ChatWindow.asr_recording"))
        self._asr_test_button.setText(_tr("SettingsWindow.asr_test_button_stop"))
        self._asr_test_button.setEnabled(True)

    def _asr_test_transcribing(self):
        self._asr_test_button.setEnabled(False)
        self._asr_test_status.setText(_tr("SettingsWindow.asr_test_transcribing"))

    def _asr_test_text(self, text):
        self._asr_test_result.setPlainText(text)
        self._asr_test_result.moveCursor(QTextCursor.MoveOperation.End)

    def _asr_test_error(self, message):
        self._asr_test_result.setPlainText(f"{_tr('SettingsWindow.asr_test_failed_title')}\n{message}")

    def _cancel_asr_test(self):
        if self._asr_test_session is not None:
            self._asr_test_button.setEnabled(False)
            self._asr_test_cancel.setEnabled(False)
            self._asr_test_status.setText(_tr("ChatWindow.asr_stopping"))
            self._asr_test_result.clear()
            self._asr_test_session.cancel()

    def _asr_test_finished(self):
        self._asr_test_session.deleteLater()
        self._asr_test_session = None
        self._show_asr_device(self._asr_device_name)
        self._asr_test_button.setText(_tr("SettingsWindow.asr_test_button_start"))
        self._asr_test_cancel.hide()
        self._refresh_asr_model()
