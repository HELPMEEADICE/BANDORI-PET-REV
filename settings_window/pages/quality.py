from settings_window.constants import *
from settings_window.widgets import *
from settings_window.workers import *
from bandori_audio.music_bounce import MUSIC_BOUNCE_KEY, music_bounce_supported


class QualityPageMixin:

    def _quality_options(self) -> list[tuple[str, str]]:
        return [
            ("performance", _tr("SettingsWindow.quality_performance")),
            ("balanced", _tr("SettingsWindow.quality_balanced")),
            ("ultra", _tr("SettingsWindow.quality_ultra")),
        ]

    def _quality_detail_text(self, profile: str) -> str:
        return _tr(f"SettingsWindow.quality_detail_{normalize_live2d_quality(profile)}")

    def _build_quality_page(self):
        page = self._make_theme_widget(QWidget())
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        title = TitleLabel(_tr("SettingsWindow.display_title"), page)
        title.setObjectName("DisplayPageTitle")
        layout.addWidget(title)
        subtitle = SubtitleLabel(_tr("SettingsWindow.display_subtitle"), page)
        subtitle.setObjectName("DisplayPageSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        bounce_label = BodyLabel(_tr("SettingsWindow.music_bounce"), page)
        self._music_bounce_switch = SwitchButton(page)
        self._music_bounce_switch.setChecked(
            bool(self._cfg.get(MUSIC_BOUNCE_KEY, False)) if self._cfg else False
        )
        self._music_bounce_switch.setEnabled(music_bounce_supported())
        bounce_row = QHBoxLayout()
        bounce_row.setContentsMargins(0, 0, 0, 0)
        bounce_row.setSpacing(10)
        bounce_row.addWidget(bounce_label)
        bounce_row.addStretch()
        bounce_row.addWidget(self._music_bounce_switch)
        layout.addLayout(bounce_row)
        bounce_hint = BodyLabel(_tr(
            "SettingsWindow.music_bounce_hint" if music_bounce_supported()
            else "SettingsWindow.music_bounce_unsupported"
        ), page)
        bounce_hint.setWordWrap(True)
        layout.addWidget(bounce_hint)

        quality_label = BodyLabel(_tr("SettingsWindow.quality_profile"), page)
        layout.addWidget(quality_label)

        self._quality_combo = OpaqueDropDownComboBox(page)
        self._quality_combo.setFixedHeight(36)
        current_index = 0
        for index, (profile, label) in enumerate(self._quality_options()):
            self._quality_combo.addItem(label, userData=profile)
            if profile == self._live2d_quality:
                current_index = index
        self._quality_combo.setCurrentIndex(current_index)
        self._quality_combo.currentIndexChanged.connect(self._on_quality_changed)
        layout.addWidget(self._quality_combo)

        self._quality_detail = BodyLabel(self._quality_detail_text(self._live2d_quality), page)
        self._quality_detail.setWordWrap(True)
        layout.addWidget(self._quality_detail)

        gpu_label = BodyLabel(_tr("SettingsWindow.gpu_acceleration"), page)
        gpu_hint = _tr("SettingsWindow.gpu_acceleration_tip")
        gpu_label.setToolTip(gpu_hint)
        self._gpu_acceleration_switch = SwitchButton(page)
        self._gpu_acceleration_switch.setChecked(self._gpu_acceleration)
        self._gpu_acceleration_switch.setToolTip(gpu_hint)
        self._gpu_acceleration_switch.checkedChanged.connect(self._on_gpu_acceleration_changed)
        gpu_row = QHBoxLayout()
        gpu_row.setContentsMargins(0, 0, 0, 0)
        gpu_row.setSpacing(10)
        gpu_row.addWidget(gpu_label)
        gpu_row.addStretch()
        gpu_row.addWidget(self._gpu_acceleration_switch)
        layout.addLayout(gpu_row)

        fps_label = BodyLabel(_tr("SettingsWindow.side_fps"), page)
        layout.addWidget(fps_label)
        self._fps_slider = Slider(Qt.Orientation.Horizontal, page)
        self._fps_slider.setRange(30, 240)
        self._fps_slider.setValue(max(30, min(240, self._fps)))
        self._fps_slider.setSingleStep(10)
        self._fps_value = BodyLabel(_tr("SettingsWindow.fps_value", v=self._fps_slider.value()), page)
        self._fps_slider.valueChanged.connect(self._on_fps_changed)
        layout.addWidget(self._fps_slider)
        layout.addWidget(self._fps_value)

        show_fps_label = BodyLabel(_tr("SettingsWindow.show_fps"), page)
        self._show_fps_switch = SwitchButton(page)
        self._show_fps_switch.setChecked(bool(self._cfg.get("show_fps", False)) if self._cfg else False)
        show_fps_row = QHBoxLayout()
        show_fps_row.setContentsMargins(0, 0, 0, 0)
        show_fps_row.setSpacing(10)
        show_fps_row.addWidget(show_fps_label)
        show_fps_row.addStretch()
        show_fps_row.addWidget(self._show_fps_switch)
        layout.addLayout(show_fps_row)

        vsync_label = BodyLabel(_tr("SettingsWindow.side_vsync"), page)
        self._vsync_switch = SwitchButton(page)
        self._vsync_switch.setChecked(self._vsync)
        self._vsync_switch.checkedChanged.connect(self._on_vsync_changed)
        vsync_row = QHBoxLayout()
        vsync_row.setContentsMargins(0, 0, 0, 0)
        vsync_row.setSpacing(10)
        vsync_row.addWidget(vsync_label)
        vsync_row.addStretch()
        vsync_row.addWidget(self._vsync_switch)
        layout.addLayout(vsync_row)
        self._on_vsync_changed(self._vsync)

        scale_label = BodyLabel(_tr("SettingsWindow.live2d_scale"), page)
        layout.addWidget(scale_label)

        scale_row = QHBoxLayout()
        scale_row.setContentsMargins(0, 0, 0, 0)
        scale_row.setSpacing(10)
        self._live2d_scale_slider = Slider(Qt.Orientation.Horizontal, page)
        self._live2d_scale_slider.setRange(LIVE2D_SCALE_MIN, LIVE2D_SCALE_MAX)
        self._live2d_scale_slider.setValue(self._live2d_scale)
        self._live2d_scale_slider.setSingleStep(5)
        self._live2d_scale_input = LineEdit(page)
        self._live2d_scale_input.setFixedWidth(76)
        self._live2d_scale_input.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._live2d_scale_input.setValidator(QIntValidator(LIVE2D_SCALE_MIN, LIVE2D_SCALE_MAX, self))
        self._live2d_scale_input.setText(str(self._live2d_scale))
        self._live2d_scale_slider.valueChanged.connect(self._on_live2d_scale_slider_changed)
        self._live2d_scale_input.editingFinished.connect(self._on_live2d_scale_input_finished)
        scale_row.addWidget(self._live2d_scale_slider, 1)
        scale_row.addWidget(self._live2d_scale_input)
        layout.addLayout(scale_row)

        moc_framing_row = QHBoxLayout()
        moc_framing_row.setContentsMargins(0, 0, 0, 0)
        moc_framing_row.setSpacing(10)
        moc_framing_row.addWidget(BodyLabel(_tr("SettingsWindow.moc_legacy_framing"), page))
        moc_framing_row.addStretch()
        self._moc_legacy_framing_switch = SwitchButton(page)
        self._moc_legacy_framing_switch.setChecked(self._moc_legacy_framing_enabled)
        self._moc_legacy_framing_switch.checkedChanged.connect(self._on_moc_legacy_framing_changed)
        moc_framing_row.addWidget(self._moc_legacy_framing_switch)
        layout.addLayout(moc_framing_row)
        moc_framing_hint = BodyLabel(_tr("SettingsWindow.moc_legacy_framing_hint"), page)
        moc_framing_hint.setWordWrap(True)
        layout.addWidget(moc_framing_hint)

        moc3_crop_label = BodyLabel(_tr("SettingsWindow.moc3_leg_crop"), page)
        self._moc3_leg_crop_switch = SwitchButton(page)
        self._moc3_leg_crop_switch.setChecked(self._moc3_leg_crop_enabled)
        self._moc3_leg_crop_switch.checkedChanged.connect(self._on_moc3_leg_crop_changed)
        moc3_crop_row = QHBoxLayout()
        moc3_crop_row.setContentsMargins(0, 0, 0, 0)
        moc3_crop_row.setSpacing(10)
        moc3_crop_row.addWidget(moc3_crop_label)
        moc3_crop_row.addStretch()
        moc3_crop_row.addWidget(self._moc3_leg_crop_switch)
        layout.addLayout(moc3_crop_row)

        moc3_crop_hint = BodyLabel(_tr("SettingsWindow.moc3_leg_crop_hint"), page)
        moc3_crop_hint.setWordWrap(True)
        layout.addWidget(moc3_crop_hint)

        moc3_height_label = BodyLabel(_tr("SettingsWindow.moc3_visible_height"), page)
        layout.addWidget(moc3_height_label)
        moc3_height_row = QHBoxLayout()
        moc3_height_row.setContentsMargins(0, 0, 0, 0)
        moc3_height_row.setSpacing(10)
        self._moc3_visible_height_slider = Slider(Qt.Orientation.Horizontal, page)
        self._moc3_visible_height_slider.setRange(
            LIVE2D_MOC3_VISIBLE_HEIGHT_MIN,
            LIVE2D_MOC3_VISIBLE_HEIGHT_MAX,
        )
        self._moc3_visible_height_slider.setValue(self._moc3_visible_height)
        self._moc3_visible_height_slider.setSingleStep(10)
        self._moc3_visible_height_slider.valueChanged.connect(self._on_moc3_visible_height_changed)
        self._moc3_visible_height_input = LineEdit(page)
        self._moc3_visible_height_input.setFixedWidth(76)
        self._moc3_visible_height_input.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._moc3_visible_height_input.setValidator(
            QIntValidator(
                LIVE2D_MOC3_VISIBLE_HEIGHT_MIN,
                LIVE2D_MOC3_VISIBLE_HEIGHT_MAX,
                self,
            )
        )
        self._moc3_visible_height_input.setText(str(self._moc3_visible_height))
        self._moc3_visible_height_input.editingFinished.connect(
            self._on_moc3_visible_height_input_finished
        )
        moc3_height_row.addWidget(self._moc3_visible_height_slider, 1)
        moc3_height_row.addWidget(self._moc3_visible_height_input)
        layout.addLayout(moc3_height_row)
        self._on_moc3_leg_crop_changed(self._moc3_leg_crop_enabled)

        reset_position_row = QHBoxLayout()
        reset_position_row.setContentsMargins(0, 0, 0, 0)
        reset_position_row.setSpacing(10)
        reset_position_hint = BodyLabel(
            _tr("SettingsWindow.reset_pet_position_hint"),
            page,
        )
        reset_position_hint.setWordWrap(True)
        reset_position_button = PushButton(
            FluentIcon.SYNC,
            _tr("SettingsWindow.reset_pet_position"),
            page,
        )
        reset_position_button.setFixedHeight(36)
        reset_position_button.clicked.connect(self._reset_pet_positions)
        reset_position_row.addWidget(reset_position_hint, 1)
        reset_position_row.addWidget(reset_position_button)
        layout.addLayout(reset_position_row)

        opacity_label = BodyLabel(_tr("SettingsWindow.side_opacity"), page)
        layout.addWidget(opacity_label)
        self._opacity_slider = Slider(Qt.Orientation.Horizontal, page)
        self._opacity_slider.setRange(20, 100)
        self._opacity_slider.setValue(int(self._opacity * 100))
        self._opacity_value = BodyLabel(_tr("SettingsWindow.opacity_value", v=int(self._opacity * 100)), page)
        self._opacity_slider.valueChanged.connect(
            lambda v: self._opacity_value.setText(_tr("SettingsWindow.opacity_value", v=v))
        )
        layout.addWidget(self._opacity_slider)
        layout.addWidget(self._opacity_value)

        layout.addSpacing(8)

        theme_label = BodyLabel(_tr("SettingsWindow.side_dark_theme"), page)
        self._theme_combo = OpaqueDropDownComboBox(page)
        self._theme_combo.setFixedHeight(36)
        theme_options = [
            (_THEME_OFF, _tr("SettingsWindow.theme_option_off")),
            (_THEME_ON, _tr("SettingsWindow.theme_option_on")),
            (_THEME_FOLLOW_SYSTEM, _tr("SettingsWindow.theme_option_follow_system")),
        ]
        current_theme = self._cfg.get("dark_theme", _THEME_FOLLOW_SYSTEM) if self._cfg else _THEME_FOLLOW_SYSTEM
        if isinstance(current_theme, bool):
            current_theme = _THEME_ON if current_theme else _THEME_OFF
        selected_index = 0
        for index, (value, label) in enumerate(theme_options):
            self._theme_combo.addItem(label, userData=value)
            if value == current_theme:
                selected_index = index
        self._theme_combo.setCurrentIndex(selected_index)
        self._theme_combo.currentIndexChanged.connect(
            lambda _: apply_app_theme(self._theme_combo.currentData())
        )
        theme_row = QHBoxLayout()
        theme_row.setContentsMargins(0, 0, 0, 0)
        theme_row.setSpacing(10)
        theme_row.addWidget(theme_label)
        theme_row.addStretch()
        theme_row.addWidget(self._theme_combo)
        layout.addLayout(theme_row)

        layout.addStretch()
        return page

    def _on_quality_changed(self, index: int):
        profile = self._quality_combo.itemData(index)
        self._live2d_quality = normalize_live2d_quality(profile)
        self._quality_detail.setText(self._quality_detail_text(self._live2d_quality))

    def _current_show_fps_setting(self) -> bool:
        if hasattr(self, "_show_fps_switch"):
            return self._show_fps_switch.isChecked()
        return bool(self._cfg.get("show_fps", False)) if self._cfg else False

    def _current_music_bounce_setting(self) -> bool:
        if hasattr(self, "_music_bounce_switch"):
            return self._music_bounce_switch.isChecked()
        return bool(self._cfg.get(MUSIC_BOUNCE_KEY, False)) if self._cfg else False

    def _on_gpu_acceleration_changed(self, checked: bool):
        self._gpu_acceleration = bool(checked)

    def _on_moc_legacy_framing_changed(self, checked: bool):
        self._moc_legacy_framing_enabled = bool(checked)

    def _on_moc3_leg_crop_changed(self, checked: bool):
        self._moc3_leg_crop_enabled = bool(checked)
        self._moc3_visible_height_slider.setEnabled(self._moc3_leg_crop_enabled)
        self._moc3_visible_height_input.setEnabled(self._moc3_leg_crop_enabled)

    def _on_moc3_visible_height_changed(self, value: int):
        self._moc3_visible_height = clamp_moc3_visible_height(value)
        self._moc3_visible_height_input.blockSignals(True)
        self._moc3_visible_height_input.setText(str(self._moc3_visible_height))
        self._moc3_visible_height_input.blockSignals(False)

    def _on_moc3_visible_height_input_finished(self):
        try:
            value = int(self._moc3_visible_height_input.text())
        except (TypeError, ValueError):
            value = self._moc3_visible_height
        self._moc3_visible_height = clamp_moc3_visible_height(value)
        self._moc3_visible_height_slider.blockSignals(True)
        self._moc3_visible_height_slider.setValue(self._moc3_visible_height)
        self._moc3_visible_height_slider.blockSignals(False)
        self._moc3_visible_height_input.setText(str(self._moc3_visible_height))

    def _set_live2d_scale_controls(self, value: int):
        value = clamp_live2d_scale(value)
        self._live2d_scale = value
        self._live2d_scale_input.blockSignals(True)
        self._live2d_scale_slider.setValue(value)
        self._live2d_scale_input.setText(str(value))
        self._live2d_scale_input.blockSignals(False)

    def _on_live2d_scale_slider_changed(self, value: int):
        self._set_live2d_scale_controls(value)

    def _on_live2d_scale_input_finished(self):
        try:
            value = int(self._live2d_scale_input.text())
        except (TypeError, ValueError):
            value = self._live2d_scale
        self._set_live2d_scale_controls(value)

    def _reset_pet_positions(self):
        send_line = getattr(self, "_ipc_output", None)
        if not send_line:
            return
        self._pet_positions_reset_pending = True
        send_line('SETTINGS\t{"reset_pet_positions": true}')
        InfoBar.success(
            _tr("SettingsWindow.reset_pet_position_success_title"),
            _tr("SettingsWindow.reset_pet_position_success_content"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
