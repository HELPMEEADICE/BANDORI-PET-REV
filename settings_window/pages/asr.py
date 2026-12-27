"""Offline voice input settings and a private, non-sending microphone test."""

from bandori_audio import asr_manager
from bandori_core.process_utils import clamp_int
from settings_window.constants import (
    BodyLabel, CardWidget, FluentContextTextEdit, FluentIcon, InfoBar, InfoBarPosition,
    PrimaryPushButton, ProgressBar, PushButton, QGridLayout, QHBoxLayout, QSizePolicy,
    Qt, QTextCursor, QUrl, QVBoxLayout, QWidget, Signal, SpinBox, StrongBodyLabel,
    SwitchButton, TitleLabel, _fluent_scrollbar_qss, _require_config_saved, _tr, _wrap_label,
    isDarkTheme,
)
from settings_window.widgets import OpaqueDropDownComboBox
from PySide6.QtCore import QSignalBlocker
from qfluentwidgets import CaptionLabel, HyperlinkLabel


class _ASRPage(QWidget):
    shown = Signal()
    hidden = Signal()

    def showEvent(self, event):
        super().showEvent(event)
        self.shown.emit()

    def hideEvent(self, event):
        super().hideEvent(event)
        # Also covers the first-run wizard and a keep-alive settings window.
        self.hidden.emit()


def _card(page, layout):
    card = CardWidget(page)
    card.setBorderRadius(12)
    content = QVBoxLayout(card)
    content.setContentsMargins(16, 12, 16, 12)
    content.setSpacing(10)
    layout.addWidget(card)
    return card, content


def _caption(text, parent):
    label = _wrap_label(CaptionLabel(text, parent))
    label.setTextColor("#535d70", "#bdc4d1")
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _switch_row(card, layout, title, hint=None):
    row = QHBoxLayout()
    labels = QVBoxLayout()
    labels.setSpacing(3)
    labels.addWidget(_wrap_label((BodyLabel if hint else StrongBodyLabel)(title, card)))
    if hint:
        labels.addWidget(_caption(hint, card))
    switch = SwitchButton(card)
    switch.setAccessibleName(title)
    row.addLayout(labels, 1)
    row.addWidget(switch)
    layout.addLayout(row)
    return switch


class ASRPageMixin:
    def _build_asr_page(self):
        page = self._make_theme_widget(_ASRPage())
        self._asr_download_worker = None
        self._asr_test_session = None
        self._asr_device_query = None
        self._asr_gpus = None
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.addWidget(_wrap_label(TitleLabel(_tr("SettingsWindow.asr_title"), page)), 1)
        save = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), page)
        save.clicked.connect(lambda: self._save_asr_config())
        header.addWidget(save)
        layout.addLayout(header)
        layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.asr_subtitle"), page)))

        model, content = _card(page, layout)
        content.setSpacing(8)
        row = QHBoxLayout()
        details = QVBoxLayout()
        details.setSpacing(4)
        details.addWidget(StrongBodyLabel("SenseVoice Small  ·  FP32", model))
        self._asr_model_status = _caption("", model)
        details.addWidget(self._asr_model_status)
        row.addLayout(details, 1)
        row.addWidget(HyperlinkLabel(
            QUrl("https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE"),
            _tr("SettingsWindow.asr_model_license"), model,
        ))
        self._asr_download_button = PrimaryPushButton(FluentIcon.DOWNLOAD, "", model)
        self._asr_download_button.clicked.connect(self._toggle_asr_download)
        row.addWidget(self._asr_download_button)
        content.addLayout(row)
        select = QHBoxLayout()
        select.setSpacing(12)
        device_title = _tr("SettingsWindow.asr_device")
        select.addWidget(BodyLabel(device_title, model))
        self._asr_device_combo = OpaqueDropDownComboBox(model)
        self._asr_device_combo.setAccessibleName(device_title)
        self._asr_device_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._asr_device_combo.setFixedHeight(34)
        self._asr_device_combo.setMaxVisibleItems(6)
        self._asr_device_combo.currentIndexChanged.connect(self._asr_device_changed)
        select.addWidget(self._asr_device_combo, 1)
        self._asr_refresh_button = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.asr_device_refresh"), model)
        self._asr_refresh_button.clicked.connect(self._query_asr_devices)
        select.addWidget(self._asr_refresh_button)
        content.addLayout(select)
        self._asr_device_notice = _caption("", model)
        self._asr_device_notice.hide()
        content.addWidget(self._asr_device_notice)
        device = QHBoxLayout()
        device.setSpacing(12)
        self._asr_device_label = BodyLabel(model)
        self._asr_device = _caption("", model)
        self._asr_device.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        device.addWidget(self._asr_device_label)
        device.addWidget(self._asr_device, 1)
        content.addLayout(device)
        self._asr_progress = ProgressBar(model)
        self._asr_progress.hide()
        content.addWidget(self._asr_progress)
        self._asr_model_error = _caption("", model)
        self._asr_model_error.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._asr_model_error.setTextColor("#b42318", "#ffaaa4")
        self._asr_model_error.hide()
        content.addWidget(self._asr_model_error)

        settings, content = _card(page, layout)
        self._asr_enabled = _switch_row(settings, content, _tr("SettingsWindow.asr_enabled"))
        self._asr_language = OpaqueDropDownComboBox(settings)
        for code, key in (
            ("auto", "auto"), ("zh", "chinese"), ("en", "english"),
            ("ja", "japanese"), ("ko", "korean"), ("yue", "cantonese"),
        ):
            self._asr_language.addItem(_tr(f"SettingsWindow.asr_language_{key}"), userData=code)
        self._asr_language.setMaxVisibleItems(6)
        self._asr_insert_mode = OpaqueDropDownComboBox(settings)
        for mode in ("append", "replace"):
            self._asr_insert_mode.addItem(_tr(f"SettingsWindow.asr_insert_{mode}"), userData=mode)
        self._asr_insert_mode.setMaxVisibleItems(2)
        self._asr_max_record_seconds = SpinBox(settings)
        self._asr_max_record_seconds.setRange(3, 300)
        fields = QGridLayout()
        fields.setHorizontalSpacing(12)
        fields.setVerticalSpacing(5)
        for column, (field, key) in enumerate((
            (self._asr_language, "language"),
            (self._asr_insert_mode, "insert_mode"),
            (self._asr_max_record_seconds, "max_record_seconds"),
        )):
            title = _tr(f"SettingsWindow.asr_{key}")
            field.setAccessibleName(title)
            field.setFixedHeight(34)
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            fields.addWidget(_wrap_label(BodyLabel(title, settings)), 0, column)
            fields.addWidget(field, 1, column)
            fields.setColumnStretch(column, (3, 5, 3)[column])
        content.addLayout(fields)
        self._asr_streaming = _switch_row(
            settings, content, _tr("SettingsWindow.asr_streaming"), _tr("SettingsWindow.asr_streaming_hint"),
        )
        self._asr_auto_send = _switch_row(
            settings, content, _tr("SettingsWindow.asr_auto_send"), _tr("SettingsWindow.asr_auto_send_hint"),
        )

        test, content = _card(page, layout)
        row = QHBoxLayout()
        row.addWidget(_wrap_label(StrongBodyLabel(_tr("SettingsWindow.asr_test_title"), test)), 1)
        self._asr_test_status = _caption("", test)
        self._asr_test_status.hide()
        row.addWidget(self._asr_test_status)
        self._asr_test_cancel = PushButton(_tr("ChatWindow.asr_cancel"), test)
        self._asr_test_cancel.clicked.connect(self._cancel_asr_test)
        self._asr_test_cancel.hide()
        row.addWidget(self._asr_test_cancel)
        self._asr_test_button = PushButton(
            FluentIcon.MICROPHONE, _tr("SettingsWindow.asr_test_button_start"), test,
        )
        self._asr_test_button.clicked.connect(self._toggle_asr_test)
        row.addWidget(self._asr_test_button)
        content.addLayout(row)
        self._asr_test_result = FluentContextTextEdit(test)
        self._asr_test_result.setAccessibleName(_tr("SettingsWindow.asr_test_title"))
        self._asr_test_result.setReadOnly(True)
        self._asr_test_result.setPlaceholderText(_tr("SettingsWindow.asr_test_placeholder"))
        self._asr_test_result.setFixedHeight(86)
        content.addWidget(self._asr_test_result)
        layout.addStretch()

        self._style_asr_result()
        self._connect_theme_changed(self._style_asr_result)
        self._load_asr_config()
        self._refresh_asr_device()
        page.shown.connect(self._refresh_asr_model)
        page.shown.connect(self._refresh_asr_device)
        page.shown.connect(self._query_asr_devices)
        page.hidden.connect(self._cancel_asr_test)
        return page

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
        selected = cfg.get("asr_device")
        self._set_asr_device_choices(selected if isinstance(selected, str) and selected else "auto")

    def _current_asr_config(self):
        return {
            "asr_enabled": self._asr_enabled.isChecked(),
            "asr_device": self._asr_device_combo.currentData(),
            "asr_language": self._asr_language.currentData(),
            "asr_insert_mode": self._asr_insert_mode.currentData(),
            "asr_streaming": self._asr_streaming.isChecked(),
            "asr_auto_send": self._asr_auto_send.isChecked(),
            "asr_max_record_seconds": self._asr_max_record_seconds.value(),
        }

    def _save_asr_config(self, show_info=True):
        if self._cfg is None or not self._asr_config_widgets_ready():
            return True
        config = self._current_asr_config()
        try:
            for key, value in config.items():
                self._cfg.set(key, value)
            if self._config_save_deferred():
                return True
            _require_config_saved(self._cfg)
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.asr_save_failed_title"), str(exc),
                duration=4000, position=InfoBarPosition.TOP, parent=self,
            )
            return False
        if show_info:
            self.settings_changed.emit(config)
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
        self._asr_model_status.setText(f"ModelScope  ·  936 MB  ·  {status}")
        if self._asr_model_error.text():
            label = _tr("SettingsWindow.asr_model_retry")
        else:
            label = _tr("SettingsWindow.asr_model_repair" if ready else "SettingsWindow.asr_model_download")
        self._asr_download_button.setText(label)
        self._asr_download_button.setIcon(FluentIcon.SYNC if ready else FluentIcon.DOWNLOAD)
        self._asr_download_button.setEnabled(True)
        unavailable = self._asr_device_combo.currentText() if self._asr_device_missing else ""
        self._asr_test_button.setEnabled(ready and not self._asr_device_missing)
        self._asr_test_button.setToolTip(unavailable if ready else status)

    def _query_asr_devices(self):
        if self._asr_device_query is not None:
            return
        self._asr_device_notice.hide()
        self._asr_refresh_button.setEnabled(False)
        self._asr_refresh_button.setText(_tr("SettingsWindow.asr_device_searching"))
        query = self._asr_device_query = asr_manager.ASRDeviceQuery(self)
        query.devices.connect(self._asr_devices_found)
        query.error.connect(self._asr_devices_error)
        query.finished.connect(self._asr_devices_finished)
        query.start()

    def _asr_devices_found(self, devices):
        self._asr_gpus = dict(devices)
        # Preserve edits made while the native process was enumerating GPUs.
        self._set_asr_device_choices(self._asr_device_combo.currentData())
        if not devices:
            self._asr_device_notice.setText(_tr("SettingsWindow.asr_device_none"))
            self._asr_device_notice.setToolTip("")
            self._asr_device_notice.show()

    def _asr_devices_error(self, message):
        self._asr_devices_found([])
        self._asr_device_notice.setText(_tr("SettingsWindow.asr_device_failed"))
        self._asr_device_notice.setToolTip(message)

    def _asr_devices_finished(self):
        self._asr_device_query.deleteLater()
        self._asr_device_query = None
        self._asr_refresh_button.setText(_tr("SettingsWindow.asr_device_refresh"))
        self._asr_refresh_button.setEnabled(True)

    def _set_asr_device_choices(self, selected):
        combo = self._asr_device_combo
        with QSignalBlocker(combo):
            combo._closeComboMenu()
            combo.clear()
            combo.addItem(_tr("SettingsWindow.asr_device_auto"), userData="auto")
            combo.addItem("CPU", userData="cpu")
            for key, name in (self._asr_gpus or {}).items():
                combo.addItem(name, userData=key)
            if combo.findData(selected) < 0:
                # A disconnected GPU must not silently become an automatic choice on Apply.
                label = _tr("SettingsWindow.asr_device_searching" if self._asr_gpus is None
                            else "SettingsWindow.asr_device_unavailable")
                combo.addItem(label, userData=selected)
                combo.setItemEnabled(combo.count() - 1, False)
            combo.setCurrentIndex(combo.findData(selected))
        self._asr_device_changed()

    def _asr_device_changed(self):
        selected = self._asr_device_combo.currentData()
        self._asr_device_missing = selected not in ("auto", "cpu") and selected not in (self._asr_gpus or {})
        self._asr_device_combo.setToolTip(selected if self._asr_device_missing else self._asr_device_combo.currentText())
        self._refresh_asr_model()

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
        self._asr_model_status.setText(f"ModelScope  ·  936 MB  ·  {percent}%")

    def _asr_download_error(self, message):
        self._asr_model_error.setText(f"{_tr('SettingsWindow.asr_model_failed')}\n{message}")
        self._asr_model_error.show()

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
        self._asr_test_result.setPlaceholderText("")
        self._asr_test_status.setText(_tr("ChatWindow.asr_preparing"))
        self._asr_test_status.show()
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
        self._asr_test_status.hide()
        self._asr_test_result.setPlaceholderText(_tr("SettingsWindow.asr_test_placeholder"))
        self._asr_test_button.setText(_tr("SettingsWindow.asr_test_button_start"))
        self._asr_test_cancel.hide()
        self._refresh_asr_model()
