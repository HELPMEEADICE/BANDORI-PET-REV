from settings_window.constants import *
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, page_layout
from settings_window.widgets import *
from settings_window.workers import *
from bandori_audio.music_bounce import MUSIC_BOUNCE_KEY, music_bounce_supported


class _DisplayRangeValidator(QIntValidator):
    """Keep a partially typed number from disagreeing with its slider on focus loss."""

    def __init__(self, slider):
        super().__init__(slider.minimum(), slider.maximum(), slider)

    def fixup(self, text):
        return str(self.parent().value())


def _display_number_controls(parent, minimum, maximum, step, value):
    slider = Slider(Qt.Orientation.Horizontal, parent)
    slider.setRange(minimum, maximum)
    slider.setSingleStep(step)
    slider.setValue(value)
    editor = LineEdit(parent)
    editor.setFixedWidth(76)
    editor.setAlignment(Qt.AlignmentFlag.AlignRight)
    editor.setValidator(_DisplayRangeValidator(slider))
    editor.setText(str(slider.value()))
    editor.setToolTip(f"{minimum}–{maximum}")
    return slider, editor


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
        layout = page_layout(
            page,
            _tr("SettingsWindow.display_title"),
            _tr("SettingsWindow.display_subtitle"),
            accent="#16a34a",
            name="DisplayPage",
        )
        self._build_display_appearance(layout)
        self._build_display_performance(layout)
        self._build_display_framing(layout)
        layout.addStretch()
        return page

    def _build_display_appearance(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.display_appearance"), FluentIcon.PALETTE)
        self._theme_combo = SettingsComboBox(group.body)
        self._theme_combo.setFixedHeight(36)
        theme_options = [
            (_THEME_OFF, _tr("SettingsWindow.theme_option_off")),
            (_THEME_ON, _tr("SettingsWindow.theme_option_on")),
            (_THEME_FOLLOW_SYSTEM, _tr("SettingsWindow.theme_option_follow_system")),
        ]
        current_theme = self._cfg.get("dark_theme", _THEME_FOLLOW_SYSTEM) if self._cfg else _THEME_FOLLOW_SYSTEM
        if isinstance(current_theme, bool):
            current_theme = _THEME_ON if current_theme else _THEME_OFF
        for index, (value, label) in enumerate(theme_options):
            self._theme_combo.addItem(label, userData=value)
            if value == current_theme:
                self._theme_combo.setCurrentIndex(index)
        self._theme_combo.currentIndexChanged.connect(
            lambda _: apply_app_theme(self._theme_combo.currentData())
        )
        group.add_row(_tr("SettingsWindow.side_dark_theme"), self._theme_combo)

        self._live2d_scale_slider, self._live2d_scale_input = _display_number_controls(
            group.body, LIVE2D_SCALE_MIN, LIVE2D_SCALE_MAX, 5, self._live2d_scale,
        )
        self._live2d_scale_slider.valueChanged.connect(self._on_live2d_scale_slider_changed)
        self._live2d_scale_input.editingFinished.connect(self._on_live2d_scale_input_finished)
        group.add_slider(
            _tr("SettingsWindow.live2d_scale"), self._live2d_scale_slider, self._live2d_scale_input,
        )

        self._opacity_slider = Slider(Qt.Orientation.Horizontal, group.body)
        self._opacity_slider.setRange(20, 100)
        self._opacity_slider.setValue(round(self._opacity * 100))
        self._opacity_value = BodyLabel(
            _tr("SettingsWindow.opacity_value", v=self._opacity_slider.value()), group.body,
        )
        self._opacity_slider.valueChanged.connect(
            lambda v: self._opacity_value.setText(_tr("SettingsWindow.opacity_value", v=v))
        )
        group.add_slider(_tr("SettingsWindow.side_opacity"), self._opacity_slider, self._opacity_value)

        supported = music_bounce_supported()
        self._music_bounce_switch = SwitchButton(group.body)
        self._music_bounce_switch.setChecked(
            bool(self._cfg.get(MUSIC_BOUNCE_KEY, False)) if self._cfg else False
        )
        self._music_bounce_switch.setEnabled(supported)
        group.add_row(
            _tr("SettingsWindow.music_bounce"), self._music_bounce_switch,
            _tr("SettingsWindow.music_bounce_hint" if supported else "SettingsWindow.music_bounce_unsupported"),
        )

        reset_button = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.reset_pet_position"), group.body)
        reset_button.setFixedHeight(36)
        reset_button.clicked.connect(self._reset_pet_positions)
        group.add_row(
            _tr("SettingsWindow.display_position"), reset_button, _tr("SettingsWindow.reset_pet_position_hint"),
        )

    def _build_display_performance(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.display_performance"), FluentIcon.SPEED_HIGH)
        self._quality_combo = SettingsComboBox(group.body)
        self._quality_combo.setFixedHeight(36)
        for index, (profile, label) in enumerate(self._quality_options()):
            self._quality_combo.addItem(label, userData=profile)
            if profile == self._live2d_quality:
                self._quality_combo.setCurrentIndex(index)
        self._quality_detail = group.add_row(
            _tr("SettingsWindow.quality_profile"), self._quality_combo,
            self._quality_detail_text(self._live2d_quality),
        )
        self._quality_combo.currentIndexChanged.connect(self._on_quality_changed)

        self._gpu_acceleration_switch = SwitchButton(group.body)
        self._gpu_acceleration_switch.setChecked(self._gpu_acceleration)
        self._gpu_acceleration_switch.checkedChanged.connect(self._on_gpu_acceleration_changed)
        group.add_row(
            _tr("SettingsWindow.gpu_acceleration"), self._gpu_acceleration_switch,
            _tr("SettingsWindow.gpu_acceleration_tip"),
        )

        self._vsync_switch = SwitchButton(group.body)
        self._vsync_switch.setChecked(self._vsync)
        self._vsync_switch.checkedChanged.connect(self._on_vsync_changed)
        group.add_row(
            _tr("SettingsWindow.side_vsync"), self._vsync_switch, _tr("SettingsWindow.display_vsync_hint"),
        )

        self._fps_slider = Slider(Qt.Orientation.Horizontal, group.body)
        self._fps_slider.setRange(30, 240)
        self._fps_slider.setValue(self._fps)
        self._fps_slider.setSingleStep(10)
        self._fps_value = BodyLabel(_tr("SettingsWindow.fps_value", v=self._fps_slider.value()), group.body)
        self._fps_slider.valueChanged.connect(self._on_fps_changed)
        group.add_slider(_tr("SettingsWindow.side_fps"), self._fps_slider, self._fps_value)
        self._on_vsync_changed(self._vsync)

        self._show_fps_switch = SwitchButton(group.body)
        self._show_fps_switch.setChecked(bool(self._cfg.get("show_fps", False)) if self._cfg else False)
        group.add_row(_tr("SettingsWindow.show_fps"), self._show_fps_switch)

    def _build_display_framing(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.display_framing"), FluentIcon.FIT_PAGE,
            collapsible=True, summary=_tr("SettingsWindow.display_framing_hint"),
        )
        self._moc_legacy_framing_switch = SwitchButton(group.body)
        self._moc_legacy_framing_switch.setChecked(self._moc_legacy_framing_enabled)
        self._moc_legacy_framing_switch.checkedChanged.connect(self._on_moc_legacy_framing_changed)
        group.add_row(
            _tr("SettingsWindow.moc_legacy_framing"), self._moc_legacy_framing_switch,
            _tr("SettingsWindow.moc_legacy_framing_hint"),
        )

        self._moc3_leg_crop_switch = SwitchButton(group.body)
        self._moc3_leg_crop_switch.setChecked(self._moc3_leg_crop_enabled)
        self._moc3_leg_crop_switch.checkedChanged.connect(self._on_moc3_leg_crop_changed)
        group.add_row(
            _tr("SettingsWindow.moc3_leg_crop"), self._moc3_leg_crop_switch,
            _tr("SettingsWindow.moc3_leg_crop_hint"),
        )

        self._moc3_visible_height_slider, self._moc3_visible_height_input = _display_number_controls(
            group.body, LIVE2D_MOC3_VISIBLE_HEIGHT_MIN, LIVE2D_MOC3_VISIBLE_HEIGHT_MAX,
            10, self._moc3_visible_height,
        )
        self._moc3_visible_height_slider.valueChanged.connect(self._on_moc3_visible_height_changed)
        self._moc3_visible_height_input.editingFinished.connect(self._on_moc3_visible_height_input_finished)
        group.add_slider(
            _tr("SettingsWindow.moc3_visible_height"),
            self._moc3_visible_height_slider, self._moc3_visible_height_input,
        )
        self._on_moc3_leg_crop_changed(self._moc3_leg_crop_enabled)

    def _on_quality_changed(self, index: int):
        profile = self._quality_combo.itemData(index)
        self._live2d_quality = normalize_live2d_quality(profile)
        detail = self._quality_detail_text(self._live2d_quality)
        self._quality_detail.setText(detail)
        self._quality_combo.setAccessibleDescription(detail)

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
        send_line('SETTINGS\t{"reset_pet_positions": true}')
        InfoBar.info(
            _tr("SettingsWindow.reset_pet_position_success_title"),
            _tr("SettingsWindow.reset_pet_position_success_content"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
