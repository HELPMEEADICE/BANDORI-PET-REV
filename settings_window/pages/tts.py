from PySide6.QtCore import QSignalBlocker

from settings_window.constants import *
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, page_layout, setting_hint
from settings_window.widgets import *
from settings_window.workers import start_settings_worker
from qfluentwidgets import SegmentedWidget


class _TTSPresetSlider(SegmentedWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(36)
        self.setIndicatorColor("#a65600", "#ffbb55")
        self.hBoxLayout.setAlignment(Qt.AlignmentFlag(0))
        for key, name in (("qwen3", "Qwen-3-TTS"), ("irodori", "Irodori-TTS-v5-Small")):
            item = self.addItem(key, name)
            item.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            item.setAccessibleName(name)
            item.installEventFilter(self)
            font = item.font()
            font.setWeight(QFont.Weight.DemiBold)
            item.setFont(font)
        self.setCurrentItem("qwen3")

    def eventFilter(self, item, event):
        if event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                key = "qwen3" if event.key() == Qt.Key.Key_Left else "irodori"
                self.setCurrentItem(key)
                self.widget(key).setFocus(Qt.FocusReason.TabFocusReason)
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item.click()
                return True
        elif event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            font = item.font()
            font.setUnderline(event.type() == QEvent.Type.FocusIn and event.reason() != Qt.FocusReason.MouseFocusReason)
            item.setFont(font)
        return super().eventFilter(item, event)


class TTSPageMixin:

    def _build_tts_page(self):
        page = self._make_theme_widget(QWidget())
        layout = page_layout(
            page, _tr("SettingsWindow.tts_title"), _tr("SettingsWindow.tts_subtitle"),
            accent="#f59e0b", name="TtsPage",
        )
        self._build_tts_service(layout)
        self._build_tts_voice(layout)
        self._build_tts_parameters(layout)
        self._build_tts_preview(layout)
        self._load_tts_config()
        self._style_tts_inputs()
        self._connect_theme_changed(self._style_tts_inputs)
        return page

    def _build_tts_service(self, layout):
        service = SettingsGroup(layout, _tr("SettingsWindow.tts_service"), FluentIcon.MICROPHONE)
        self._tts_enabled = SwitchButton(service.body)
        service.add_row(_tr("SettingsWindow.tts_enabled"), self._tts_enabled)
        service.divider()
        self._tts_qwen_settings = {}
        self._tts_preset = _TTSPresetSlider(service.body)
        self._tts_preset.setAccessibleName(_tr("SettingsWindow.tts_service"))
        self._tts_preset.currentItemChanged.connect(self._switch_tts_preset)
        presets = QVBoxLayout()
        presets.setSpacing(5)
        presets.addWidget(self._tts_preset)
        self._tts_preset_hint = setting_hint(_tr("SettingsWindow.tts_qwen_hint"), service.body)
        presets.addWidget(self._tts_preset_hint)
        service.body_layout.addLayout(presets)
        self._tts_api_url = FluentContextLineEdit(service.body)
        self._tts_api_url.setPlaceholderText("http://127.0.0.1:9880/")
        self._tts_api_url.setFixedHeight(36)
        service.add_field(_tr("SettingsWindow.tts_api_url"), self._tts_api_url)

    def _build_tts_voice(self, layout):
        voice = SettingsGroup(layout, _tr("SettingsWindow.tts_voice"), FluentIcon.LANGUAGE)
        self._tts_language = SettingsComboBox(voice.body)
        self._tts_language.addItem(_tr("SettingsWindow.tts_language_chinese"), userData="Chinese")
        self._tts_language.addItem(_tr("SettingsWindow.tts_language_japanese"), userData="Japanese")
        self._tts_language.addItem(_tr("SettingsWindow.tts_language_english"), userData="English")
        self._tts_language.setFixedHeight(36)
        voice.add_row(_tr("SettingsWindow.tts_language"), self._tts_language)
        self._tts_reference_character = SettingsComboBox(voice.body)
        self._tts_reference_character.addItem(_tr("SettingsWindow.tts_reference_auto"), userData="")
        ref_paths = []
        for folder in ("audio_reference", "revue_starlight_audio_reference"):
            ref_dir = app_base_dir() / folder
            for suffix in ("*.mp3", "*.wav", "*.flac", "*.ogg", "*.m4a"):
                ref_paths.extend(ref_dir.glob(suffix))
        seen_refs = set()
        for audio_path in sorted(ref_paths, key=lambda path: path.stem):
            key = audio_path.stem
            if key in seen_refs:
                continue
            seen_refs.add(key)
            display = self._model_manager.get_display_name(key) if key in self._model_manager.characters else key
            self._tts_reference_character.addItem(display, userData=key)
        self._tts_reference_character.setFixedHeight(36)
        voice.add_row(_tr("SettingsWindow.tts_reference"), self._tts_reference_character)
        self._tts_translate_to_selected_language = SwitchButton(voice.body)
        self._tts_translate_to_selected_language.setChecked(True)
        voice.add_row(
            _tr("SettingsWindow.tts_translate_to_selected_language"), self._tts_translate_to_selected_language,
            _tr("SettingsWindow.tts_translate_hint"),
        )
        self._tts_use_reference_text = SwitchButton(voice.body)
        voice.add_row(
            _tr("SettingsWindow.tts_use_reference_text"), self._tts_use_reference_text,
            _tr("SettingsWindow.tts_reference_text_hint"),
        )

    def _build_tts_parameters(self, layout):
        group = self._tts_parameters = SettingsGroup(
            layout, _tr("SettingsWindow.tts_parameters"), FluentIcon.MIX_VOLUMES, collapsible=True,
        )
        self._tts_temperature = FluentContextLineEdit(group.body)
        self._tts_temperature.setPlaceholderText("0.9")
        self._tts_temperature.setFixedSize(100, 36)
        self._tts_temperature.setAlignment(Qt.AlignmentFlag.AlignRight)
        temp_validator = QDoubleValidator(0.01, 2.0, 2, self._tts_temperature)
        temp_validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        self._tts_temperature.setValidator(temp_validator)
        group.add_row(
            _tr("SettingsWindow.tts_temperature"), self._tts_temperature,
            _tr("SettingsWindow.tts_temperature_hint"),
        )
        self._tts_streaming = SwitchButton(group.body)
        self._tts_streaming.setChecked(True)
        self._tts_stream_label = group.add_row(
            _tr("SettingsWindow.tts_streaming"), self._tts_streaming, _tr("SettingsWindow.tts_stream_hint"),
        )
        self._tts_temperature.textChanged.connect(self._refresh_tts_parameters)
        self._tts_streaming.checkedChanged.connect(self._refresh_tts_parameters)
        self._refresh_tts_parameters()

    def _refresh_tts_parameters(self):
        state = _tr("ChatCommand.state_on" if self._tts_streaming.isChecked() else "ChatCommand.state_off")
        temperature = self._tts_temperature.text().strip() or "0.9"
        self._tts_parameters.setSummary(_tr(
            "SettingsWindow.tts_parameters_summary", temperature=temperature, streaming=state,
        ))

    def _build_tts_preview(self, layout):
        preview = SettingsGroup(layout, _tr("SettingsWindow.tts_preview"), FluentIcon.HEADPHONE)
        self._tts_test_text = FluentContextTextEdit(preview.body)
        self._tts_test_text.setPlaceholderText(_tr("SettingsWindow.tts_test_default_text"))
        self._tts_test_text.setFixedHeight(84)
        preview.add_field(
            _tr("SettingsWindow.tts_test_text"), self._tts_test_text,
            _tr("SettingsWindow.tts_test_text_placeholder"),
        )
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self._tts_test_button = PushButton(FluentIcon.PLAY, _tr("SettingsWindow.tts_test_button"), preview.body)
        self._tts_test_button.setFixedHeight(36)
        self._tts_test_button.setEnabled(_SETTINGS_TTS_AVAILABLE)
        self._tts_test_button.clicked.connect(self._test_tts)
        actions.addWidget(self._tts_test_button)
        save = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), preview.body)
        save.setFixedHeight(36)
        save.clicked.connect(lambda: self._save_tts_config())
        actions.addWidget(save, 1)
        preview.body_layout.addLayout(actions)

    def _tts_config_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_tts_enabled",
                "_tts_preset",
                "_tts_api_url",
                "_tts_language",
                "_tts_reference_character",
                "_tts_temperature",
                "_tts_streaming",
                "_tts_translate_to_selected_language",
                "_tts_use_reference_text",
            )
        )

    def _style_tts_inputs(self):
        if not self._tts_config_widgets_ready():
            return
        dark = isDarkTheme()
        input_bg = "#282828" if dark else "#ffffff"
        input_border = "#505050" if dark else "#d0d0d0"
        text_color = "#e8e8e8" if dark else "#000000"
        style = f"""
            QLineEdit, QTextEdit {{
                background: {input_bg};
                color: {text_color};
                border: 1px solid {input_border};
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 13px;
            }}
            QTextEdit {{
                padding: 6px 10px;
            }}
            QLineEdit:focus, QTextEdit:focus {{
                border-color: {"#c2c6cb" if dark else "#54595f"};
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """
        self._tts_api_url.setStyleSheet(style)
        self._tts_temperature.setStyleSheet(style)
        self._tts_test_text.setStyleSheet(style)

    def _tts_options(self):
        return {
            "tts_language": self._tts_language.itemData(self._tts_language.currentIndex()) or "Chinese",
            "tts_streaming": self._tts_streaming.isChecked(),
            "tts_translate_to_selected_language": self._tts_translate_to_selected_language.isChecked(),
        }

    def _switch_tts_preset(self, key):
        irodori = key == "irodori"
        if irodori:
            self._tts_qwen_settings = self._tts_options()
        self._apply_tts_preset(irodori, {} if irodori else self._tts_qwen_settings)

    def _apply_tts_preset(self, irodori, options):
        with QSignalBlocker(self._tts_preset):
            self._tts_preset.setCurrentItem("irodori" if irodori else "qwen3")
        language = "Japanese" if irodori else options.get("tts_language", "Chinese")
        for i in range(self._tts_language.count()):
            if self._tts_language.itemData(i) == language:
                self._tts_language.setCurrentIndex(i)
                break
        self._tts_language.setEnabled(not irodori)
        self._tts_translate_to_selected_language.setChecked(
            irodori or bool(options.get("tts_translate_to_selected_language", True))
        )
        self._tts_translate_to_selected_language.setEnabled(not irodori)
        self._tts_streaming.setChecked(bool(options.get("tts_streaming", not irodori)))
        preset_hint = _tr("SettingsWindow.tts_irodori_hint" if irodori else "SettingsWindow.tts_qwen_hint")
        self._tts_preset_hint.setText(preset_hint)
        self._tts_preset.setAccessibleDescription(preset_hint)
        stream_hint = _tr("SettingsWindow.tts_stream_hint")
        if irodori:
            stream_hint += _tr("SettingsWindow.tts_not_recommended")
        self._tts_stream_label.setText(stream_hint)
        self._tts_streaming.setAccessibleDescription(stream_hint)
        self._tts_streaming.indicator.setAccessibleDescription(stream_hint)

    def _load_tts_config(self):
        if self._cfg and self._tts_config_widgets_ready():
            self._tts_enabled.setChecked(bool(self._cfg.get("tts_enabled", False)))
            self._tts_api_url.setText(self._cfg.get("tts_api_url", "http://127.0.0.1:9880/"))
            saved_qwen = self._cfg.get("tts_qwen_settings", {})
            self._tts_qwen_settings = saved_qwen if isinstance(saved_qwen, dict) else {}
            self._apply_tts_preset(self._cfg.get("tts_preset") == "irodori", self._cfg)
            saved_ref = self._cfg.get("tts_reference_character", "")
            for i in range(self._tts_reference_character.count()):
                if self._tts_reference_character.itemData(i) == saved_ref:
                    self._tts_reference_character.setCurrentIndex(i)
                    break
            self._tts_temperature.setText(str(self._cfg.get("tts_temperature", 0.9)))
            self._tts_use_reference_text.setChecked(bool(self._cfg.get("tts_use_reference_text", False)))

    def _current_tts_config(self, include_llm: bool = False) -> dict:
        try:
            temperature = max(0.01, min(2.0, float(self._tts_temperature.text().strip().replace(",", ".") or "0.9")))
        except ValueError:
            temperature = 0.9
        self._tts_temperature.setText(str(temperature))
        config = {
            "tts_enabled": self._tts_enabled.isChecked(),
            "tts_preset": self._tts_preset.currentRouteKey(),
            "tts_qwen_settings": self._tts_qwen_settings if self._tts_preset.currentRouteKey() == "irodori" else {},
            **self._tts_options(),
            "tts_api_url": self._tts_api_url.text().strip() or "http://127.0.0.1:9880/",
            "tts_reference_character": self._tts_reference_character.itemData(self._tts_reference_character.currentIndex()) or "",
            "tts_temperature": temperature,
            "tts_use_reference_text": self._tts_use_reference_text.isChecked(),
        }
        if include_llm and self._cfg:
            for key in (
                "llm_api_url",
                "llm_api_key",
                "llm_model_id",
                "llm_aux_api_url",
                "llm_aux_api_key",
                "llm_aux_model_id",
                "llm_aux_enable_thinking",
            ):
                config[key] = self._cfg.get(key, None)
        return config

    def _save_tts_config(self, show_info: bool = True) -> bool:
        if not self._cfg or not self._tts_config_widgets_ready():
            return True
        try:
            config = self._current_tts_config()
            for key, value in config.items():
                self._cfg.set(key, value)
            if not self._config_save_deferred():
                _require_config_saved(self._cfg)
            if show_info:
                InfoBar.success(
                    _tr("SettingsWindow.tts_saved_title"),
                    _tr("SettingsWindow.tts_saved_content"),
                    duration=2000,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )
            return True
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.tts_save_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    def _test_tts(self):
        if getattr(self, "_tts_test_running", False):
            return
        if not _ensure_settings_tts_available():
            self._set_tts_test_running(False)
            InfoBar.warning(
                _tr("SettingsWindow.tts_test_unavailable_title", default="TTS 不可用"),
                _tr("SettingsWindow.tts_test_unavailable_content", default="当前环境缺少 TTS 播放依赖，无法进行测试播放。"),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        if not (self._cfg and self._tts_config_widgets_ready()):
            return

        from bandori_audio.tts_manager import TTSPlayer as _TTSPlayer, TTSRequestWorker as _TTSRequestWorker

        config = self._current_tts_config(include_llm=True)
        test_text = self._tts_test_text.toPlainText().strip()
        if not test_text:
            test_text = _tr("SettingsWindow.tts_test_default_text", default="你好，这是一段 TTS 测试语音。")

        test_character = str(config.get("tts_reference_character", "") or "").strip() or self._current_char
        if not test_character:
            for index in range(self._tts_reference_character.count()):
                candidate = str(self._tts_reference_character.itemData(index) or "").strip()
                if candidate:
                    test_character = candidate
                    break
        if not test_character:
            InfoBar.warning(
                _tr("SettingsWindow.tts_test_missing_reference_title", default="缺少参考音频"),
                _tr("SettingsWindow.tts_test_missing_reference_content", default="请先选择参考音频角色，或确保当前模型角色有对应参考音频。"),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return

        self._save_tts_config(show_info=False)
        self._stop_tts_test_playback()
        self._set_tts_test_running(True)
        self._tts_test_failed = False
        self._tts_test_received_audio = False
        if getattr(self, "_tts_test_player", None) is None:
            try:
                self._tts_test_player = _TTSPlayer(self)
            except (ImportError, OSError, RuntimeError) as exc:
                self._on_tts_test_error(str(exc))
                return
            self._tts_test_player.error.connect(self._on_tts_test_error)
            self._tts_test_player.playback_finished.connect(self._on_tts_test_playback_finished)
        self._tts_test_worker = _TTSRequestWorker(0, 0, test_text, test_character, config, self)
        self._tts_test_worker.audio_ready.connect(self._on_tts_test_audio_ready)
        self._tts_test_worker.error.connect(self._on_tts_test_error)
        self._tts_test_worker.finished.connect(self._on_tts_test_finished)
        start_settings_worker(self, self._tts_test_worker)

    def _set_tts_test_running(self, running: bool):
        self._tts_test_running = running
        button = getattr(self, "_tts_test_button", None)
        if button is not None:
            button.setText(_tr("SettingsWindow.tts_test_running" if running else "SettingsWindow.tts_test_button"))
            button.setEnabled(_SETTINGS_TTS_AVAILABLE and not running)

    def _stop_tts_test_playback(self):
        worker = getattr(self, "_tts_test_worker", None)
        if worker is not None and worker.isRunning():
            self._retire_settings_worker(worker)
            self._tts_test_worker = None
        player = getattr(self, "_tts_test_player", None)
        if player is not None:
            player.stop()

    def _on_tts_test_audio_ready(self, _sequence: int, _generation: int, audio: bytes, media_type: str):
        if self.sender() is not getattr(self, "_tts_test_worker", None):
            return
        if not audio or getattr(self, "_tts_test_player", None) is None:
            return
        self._tts_test_received_audio = True
        self._tts_test_player.enqueue(audio, media_type)

    def _on_tts_test_finished(self):
        if self.sender() is not getattr(self, "_tts_test_worker", None):
            return
        self._tts_test_worker = None
        if getattr(self, "_tts_test_failed", False):
            self._set_tts_test_running(False)
            return
        if not getattr(self, "_tts_test_received_audio", False):
            self._set_tts_test_running(False)
            InfoBar.warning(
                _tr("SettingsWindow.tts_test_empty_title", default="测试未返回音频"),
                _tr("SettingsWindow.tts_test_empty_content", default="TTS 请求已完成，但没有收到可播放的音频数据。"),
                duration=3000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        InfoBar.success(
            _tr("SettingsWindow.tts_test_success_title", default="正在播放测试语音"),
            _tr("SettingsWindow.tts_test_success_content", default="已收到 TTS 音频并开始播放。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _on_tts_test_playback_finished(self):
        self._set_tts_test_running(False)

    def _on_tts_test_error(self, msg: str):
        sender = self.sender()
        if isinstance(sender, QThread) and sender is not getattr(self, "_tts_test_worker", None):
            return
        self._tts_test_failed = True
        self._set_tts_test_running(False)
        player = getattr(self, "_tts_test_player", None)
        if player is not None:
            player.stop()
        InfoBar.error(
            _tr("SettingsWindow.tts_test_failed_title", default="TTS 测试失败"),
            msg,
            duration=4000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
