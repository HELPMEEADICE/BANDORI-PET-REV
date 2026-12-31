from settings_window.transactions import SavedValues, commit_settings, config_action
import re

from settings_window.constants import (
    ALARM_CONFIG_KEY, BodyLabel, CARE_DESKTOP_STATES, CheckBox, ComboBox, DISPLAY_MODE_FLOATING,
    DISPLAY_MODE_SYSTEM, FluentIcon, InfoBar, InfoBarPosition, LineEdit, POMODORO_CONFIG_KEY,
    PROACTIVE_CARE_POLICY_CONFIG_KEY, PROACTIVE_COMPANION_CONFIG_KEY, PrimaryPushButton, PushButton,
    QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QTime, QTimer, QVBoxLayout, QWidget, Qt,
    REMINDER_DISPLAY_MODE_KEY, SpinBox, StrongBodyLabel, SwitchButton, TimeEdit, _tr,
    _wrap_label, create_alarm, create_pomodoro, default_reminder_character, isDarkTheme, normalize_alarms,
    normalize_display_mode, normalize_pomodoros, normalize_proactive_care_policy,
    normalize_proactive_companion, parse_iso_datetime, pomodoro_phase_label, repeat_days_label,
)
from settings_window.setting_cards import (
    AdaptiveRow, SettingsGroup, SettingsNameComboBox, _label_control, page_layout, setting_hint,
)


class _FieldPair(AdaptiveRow):
    """Keep labels above their inputs, stacking the fields on narrow pages."""

    def __init__(self, parent):
        super().__init__(parent, breakpoint=480, spacing=12)

    def add_field(self, title, control):
        field = QVBoxLayout()
        field.setSpacing(5)
        field.addWidget(_wrap_label(BodyLabel(title, self)))
        _label_control(control, title, "")
        control.setFixedHeight(36)
        control.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.addWidget(control)
        self.row.addLayout(field, 1)


class ReminderPageMixin:
    def _build_reminder_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("reminderPage")
        layout = page_layout(
            page, _tr("SettingsWindow.reminder_title"), _tr("SettingsWindow.reminder_subtitle"),
            name="Reminders", accent="#ef4444",
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        layout.setAlignment(Qt.AlignmentFlag(0))
        display = SettingsGroup(layout, _tr("SettingsWindow.reminder_display_mode"), FluentIcon.RINGER)
        self._reminder_display_mode = SettingsNameComboBox(display.body)
        self._reminder_display_mode.add_choice(_tr("SettingsWindow.reminder_display_floating"), DISPLAY_MODE_FLOATING)
        self._reminder_display_mode.add_choice(_tr("SettingsWindow.reminder_display_system"), DISPLAY_MODE_SYSTEM)
        self._reminder_display_mode.setAccessibleName(_tr("SettingsWindow.reminder_display_mode"))
        self._add_reminder_save_row(display, self._reminder_display_mode)
        self._build_alarm_panel(layout)
        self._build_pomodoro_panel(layout)
        self._build_proactive_panel(page, layout)

        commands = SettingsGroup(
            layout, _tr("SettingsWindow.reminder_commands"), FluentIcon.COMMAND_PROMPT,
            collapsible=True, summary="@clock   ·   @pomodoro",
        )
        commands.body_layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.alarm_command_hint"), commands.body)))
        commands.divider()
        commands.body_layout.addWidget(_wrap_label(BodyLabel(_tr("SettingsWindow.pomodoro_command_hint"), commands.body)))
        layout.addStretch()

        self._proactive_save_timer = QTimer(page)
        self._proactive_save_timer.setSingleShot(True)
        self._proactive_save_timer.timeout.connect(self._save_proactive_controls_now)
        self._load_reminder_config()
        self._proactive_enabled_switch.checkedChanged.connect(self._on_proactive_global_enabled_changed)
        self._proactive_character_combo.currentIndexChanged.connect(lambda _index: self._schedule_proactive_save())
        self._style_reminder_page(page)
        self._connect_theme_changed(lambda: self._style_reminder_page(page))
        return page

    def _add_reminder_save_row(self, group, combo):
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(combo, 1)
        save = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), group.body)
        save.setAccessibleName(f"{save.text()} · {group.accessibleName()}")
        save.setFixedHeight(36)
        save.clicked.connect(lambda: self._save_reminder_config(show_info=True, emit_update=True))
        row.addWidget(save)
        group.body_layout.addLayout(row)

    @staticmethod
    def _reminder_list(group):
        widget = QWidget(group.body)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        group.body_layout.addWidget(widget)
        return widget, layout

    @staticmethod
    def _add_reminder_fields(group, prefix):
        fields = _FieldPair(group.body)
        description = LineEdit(fields)
        description.setPlaceholderText(_tr(f"SettingsWindow.{prefix}_description_placeholder"))
        fields.add_field(_tr(f"SettingsWindow.{prefix}_description"), description)
        character = SettingsNameComboBox(fields)
        fields.add_field(_tr("SettingsWindow.reminder_character"), character)
        group.body_layout.addWidget(fields)
        return description, character

    def _build_alarm_panel(self, layout):
        alarm = SettingsGroup(layout, _tr("SettingsWindow.alarm_section_title"), FluentIcon.DATE_TIME)
        fields = _FieldPair(alarm.body)
        self._alarm_time_edit = TimeEdit(fields)
        self._alarm_time_edit.setDisplayFormat("HH:mm")
        self._alarm_time_edit.setTime(QTime.currentTime().addSecs(3600))
        self._alarm_time_edit.setCustomFocusedBorderColor("#54595f", "#c2c6cb")
        fields.add_field(_tr("SettingsWindow.alarm_time"), self._alarm_time_edit)
        self._alarm_repeat_combo = SettingsNameComboBox(fields)
        for key, days in (
            ("none", []), ("daily", list(range(7))), ("weekdays", list(range(5))),
            ("weekends", [5, 6]), ("custom", "custom"),
        ):
            self._alarm_repeat_combo.add_choice(_tr("SettingsWindow.alarm_repeat_" + key), days)
        fields.add_field(_tr("SettingsWindow.alarm_repeat"), self._alarm_repeat_combo)
        alarm.body_layout.addWidget(fields)

        self._alarm_weekday_widget = QWidget(alarm.body)
        weekdays = QGridLayout(self._alarm_weekday_widget)
        weekdays.setContentsMargins(0, 0, 0, 0)
        weekdays.setSpacing(6)
        self._alarm_weekday_checks = []
        for index, key in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun")):
            check = CheckBox(_tr("ReminderCore.weekday_" + key), self._alarm_weekday_widget)
            check.setProperty("weekday", index)
            self._alarm_weekday_checks.append(check)
            weekdays.addWidget(check, index // 4, index % 4)
        alarm.body_layout.addWidget(self._alarm_weekday_widget)
        self._alarm_repeat_combo.currentIndexChanged.connect(self._on_alarm_repeat_changed)
        self._on_alarm_repeat_changed()

        self._alarm_description, self._alarm_character_combo = self._add_reminder_fields(alarm, "alarm")
        add_alarm = PrimaryPushButton(FluentIcon.ADD, _tr("SettingsWindow.alarm_add"), alarm.body)
        add_alarm.setFixedHeight(36)
        add_alarm.clicked.connect(self._add_alarm_from_form)
        alarm.body_layout.addWidget(add_alarm)
        self._alarm_list_widget, self._alarm_list_layout = self._reminder_list(alarm)

    def _build_pomodoro_panel(self, layout):
        pomodoro = SettingsGroup(
            layout, _tr("SettingsWindow.pomodoro_section_title"), FluentIcon.STOP_WATCH,
            summary=_tr("SettingsWindow.pomodoro_repeat_hint"),
        )
        self._pomodoro_repeat_count = SpinBox(pomodoro.body)
        self._pomodoro_repeat_count.setRange(1, 24)
        self._pomodoro_repeat_count.setValue(1)
        self._pomodoro_repeat_count.setFixedSize(118, 36)
        pomodoro.add_row(_tr("SettingsWindow.pomodoro_repeat_count"), self._pomodoro_repeat_count)
        self._pomodoro_description, self._pomodoro_character_combo = self._add_reminder_fields(pomodoro, "pomodoro")
        start = PrimaryPushButton(FluentIcon.PLAY, _tr("SettingsWindow.pomodoro_start"), pomodoro.body)
        start.setFixedHeight(36)
        start.clicked.connect(self._add_pomodoro_from_form)
        pomodoro.body_layout.addWidget(start)
        self._pomodoro_list_widget, self._pomodoro_list_layout = self._reminder_list(pomodoro)

    def _build_proactive_panel(self, page, layout):
        title = _tr("SettingsWindow.proactive_section_title")
        hint = _tr("SettingsWindow.proactive_section_hint")
        self._proactive_enabled_switch = SwitchButton(page)
        _label_control(self._proactive_enabled_switch, title, hint)
        group = self._proactive_group = SettingsGroup(
            layout, title, FluentIcon.HEART, summary=hint,
            header_action=self._proactive_enabled_switch, collapsible=True,
        )
        group.toggle.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        character = _tr("SettingsWindow.reminder_character")
        group.body_layout.addWidget(_wrap_label(BodyLabel(character, group.body)))
        self._proactive_character_combo = SettingsNameComboBox(group.body)
        self._proactive_character_combo.setAccessibleName(character)
        self._add_reminder_save_row(group, self._proactive_character_combo)
        self._proactive_list_widget, self._proactive_list_layout = self._reminder_list(group)

    def _build_care_policy_panel(self, parent: QWidget) -> QWidget:
        panel = QWidget(parent)
        panel.setObjectName("carePolicySection")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        title = _tr("SettingsWindow.care_policy_title")
        hint = _tr("SettingsWindow.care_policy_hint")
        self._care_policy_enabled = SwitchButton(panel)
        _label_control(self._care_policy_enabled, title, hint)
        self._care_policy_enabled.checkedChanged.connect(self._schedule_care_save)
        policy = SettingsGroup(layout, title, FluentIcon.QUIET_HOURS,
                               header_action=self._care_policy_enabled, summary=hint)
        self._care_policy_quiet_enabled = SwitchButton(policy.body)
        self._care_policy_quiet_enabled.checkedChanged.connect(self._schedule_care_save)
        policy.add_row(_tr("SettingsWindow.care_policy_quiet_hours"), self._care_policy_quiet_enabled)
        quiet = QHBoxLayout()
        self._care_policy_quiet_start = TimeEdit(policy.body)
        self._care_policy_quiet_end = TimeEdit(policy.body)
        for key, edit in (("start", self._care_policy_quiet_start), ("end", self._care_policy_quiet_end)):
            edit.setDisplayFormat("HH:mm")
            edit.setFixedHeight(36)
            edit.setCustomFocusedBorderColor("#54595f", "#c2c6cb")
            edit.setAccessibleName(_tr("SettingsWindow.care_quiet_" + key))
            edit.setToolTip(edit.accessibleName())
            edit.timeChanged.connect(self._schedule_care_save)
            if key == "end":
                quiet.addWidget(BodyLabel("—", policy.body))
            quiet.addWidget(edit, 1)
        policy.body_layout.addLayout(quiet)

        drawer = self._care_rules_drawer = SettingsGroup(
            layout, _tr("SettingsWindow.care_rules_details"), FluentIcon.MIX_VOLUMES, collapsible=True,
        )
        drawer.setObjectName("carePolicyRulesDrawer")
        drawer.body_layout.addWidget(setting_hint(_tr("SettingsWindow.care_policy_columns_hint"), drawer.body))
        self._care_policy_rule_widgets = {}
        for state in CARE_DESKTOP_STATES:
            drawer.divider()
            self._add_care_rule(drawer, state)
        self._load_care_policy_controls()
        return panel

    def _add_care_rule(self, drawer, state):
        title = self._care_policy_state_label(state)
        parent = drawer.body
        drawer.body_layout.addWidget(_wrap_label(StrongBodyLabel(title, parent)))
        controls = QHBoxLayout()
        controls.setSpacing(10)
        mode = SettingsNameComboBox(parent)
        for key in ("normal", "quiet", "silent", "encourage"):
            mode.add_choice(self._care_policy_mode_label(key), key)
        mode.currentIndexChanged.connect(self._schedule_care_save)
        multiplier = SettingsNameComboBox(parent)
        for value in (0.5, 0.7, 1.0, 1.5, 2.0, 3.0, 4.0):
            multiplier.add_choice(f"{value:g}x", value)
        multiplier.currentIndexChanged.connect(self._schedule_care_save)
        for key, widget in (("mode", mode), ("multiplier", multiplier)):
            label = _tr("SettingsWindow.care_policy_" + key)
            widget.setAccessibleName(f"{title} · {label}")
            field = QVBoxLayout()
            field.setSpacing(4)
            field.addWidget(setting_hint(label, parent))
            field.addWidget(widget)
            controls.addLayout(field, 2 if key == "mode" else 1)
        drawer.body_layout.addLayout(controls)
        flags = AdaptiveRow(parent, breakpoint=350)
        widgets = {"mode": mode, "cooldown_multiplier": multiplier}
        for key, config_key in (("screen", "allow_screen_awareness"), ("lifestyle", "allow_lifestyle_reminders")):
            label = _tr("SettingsWindow.care_policy_allow_" + key)
            check = CheckBox(label, parent)
            check.setAccessibleName(f"{title} · {label}")
            check.stateChanged.connect(self._schedule_care_save)
            flags.row.addWidget(check, 1)
            widgets[config_key] = check
        drawer.body_layout.addWidget(flags)
        self._care_policy_rule_widgets[state] = widgets

    def _care_policy_state_label(self, state: str) -> str:
        return _tr(f"SettingsWindow.care_policy_state_{state}", default={
            "gaming": "游戏",
            "media": "媒体",
            "coding": "编码",
            "writing": "写作",
            "chatting": "聊天",
            "web": "网页",
            "desktop": "桌面",
            "idle": "空闲",
            "unknown": "未知",
        }.get(state, state))

    def _care_policy_mode_label(self, mode: str) -> str:
        # 语气模式只影响开口的口吻（silent 还会拦截非重要提醒），与频率无关——
        # 频率由相邻的「频率倍率」单独控制。
        return _tr(f"SettingsWindow.care_policy_mode_{mode}", default={
            "normal": "正常",
            "quiet": "轻声",
            "silent": "静默",
            "encourage": "增强关怀",
        }.get(mode, mode))

    def _set_combo_data(self, combo: ComboBox, value):
        for index in range(combo.count()):
            if combo.itemData(index) == value:
                combo.setCurrentIndex(index)
                return
        combo.setCurrentIndex(0)

    def _on_alarm_repeat_changed(self):
        if not hasattr(self, "_alarm_repeat_combo"):
            return
        custom = self._alarm_repeat_combo.itemData(self._alarm_repeat_combo.currentIndex()) == "custom"
        self._alarm_weekday_widget.setVisible(custom)

    def _reminder_characters(self) -> list[str]:
        result = []
        seen = set()
        for item in self._configured_models:
            character = str(item.get("character", "") or "").strip()
            if character and character not in seen:
                result.append(character)
                seen.add(character)
        if not result and self._cfg:
            models = self._cfg.get("models", [])
            if isinstance(models, list):
                for item in models:
                    if isinstance(item, dict):
                        character = str(item.get("character", "") or "").strip()
                        if character and character not in seen:
                            result.append(character)
                            seen.add(character)
        if self._current_char and self._current_char not in seen:
            result.insert(0, self._current_char)
        return result or list(self._model_manager.characters[:12])

    def _fill_reminder_character_combo(self, combo: ComboBox, selected: str = ""):
        combo.clear()
        characters = self._reminder_characters()
        default_char = selected or (default_reminder_character(self._cfg) if self._cfg else "")
        for character in characters:
            combo.add_choice(self._model_manager.get_display_name(character), character)
        if combo.count() <= 0 and default_char:
            combo.add_choice(default_char, default_char)
        for index in range(combo.count()):
            if combo.itemData(index) == default_char:
                combo.setCurrentIndex(index)
                return

    def _selected_reminder_character(self, combo: ComboBox) -> str:
        if combo.count() <= 0:
            return default_reminder_character(self._cfg) if self._cfg else ""
        return str(combo.itemData(combo.currentIndex()) or "").strip()

    def _alarm_repeat_days_from_form(self) -> list[int]:
        value = self._alarm_repeat_combo.itemData(self._alarm_repeat_combo.currentIndex())
        if value == "custom":
            return [index for index, check in enumerate(self._alarm_weekday_checks) if check.isChecked()]
        return list(value or [])

    def _load_reminder_config(self):
        if not self._cfg:
            return
        mode = normalize_display_mode(self._cfg.get(REMINDER_DISPLAY_MODE_KEY, DISPLAY_MODE_FLOATING))
        for index in range(self._reminder_display_mode.count()):
            if self._reminder_display_mode.itemData(index) == mode:
                self._reminder_display_mode.setCurrentIndex(index)
                break
        self._fill_reminder_character_combo(self._alarm_character_combo)
        self._fill_reminder_character_combo(self._pomodoro_character_combo)
        proactive = normalize_proactive_companion(self._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY, {}))
        self._loading_proactive_controls = True
        self._proactive_enabled_switch.setChecked(bool(proactive.get("enabled", False)))
        self._fill_reminder_character_combo(self._proactive_character_combo, proactive.get("character", ""))
        self._loading_proactive_controls = False
        self._load_care_policy_controls()
        self._on_alarm_repeat_changed()
        self._refresh_reminder_lists()

    @staticmethod
    def _editable_policy(value):
        from bandori_core.proactive_care_policy import editable_care_policy
        return editable_care_policy(value)

    def _apply_reminder_remote_settings(self, data: dict):
        """Reflect reminder changes pushed from other processes (e.g. chat @clock / @pomodoro)."""
        if not isinstance(data, dict) or not self._cfg:
            return
        reminder_keys = (
            ALARM_CONFIG_KEY,
            POMODORO_CONFIG_KEY,
            PROACTIVE_COMPANION_CONFIG_KEY,
            PROACTIVE_CARE_POLICY_CONFIG_KEY,
            REMINDER_DISPLAY_MODE_KEY,
        )
        if not any(key in data for key in reminder_keys):
            return
        if ALARM_CONFIG_KEY in data:
            self._cfg.set(ALARM_CONFIG_KEY, normalize_alarms(data.get(ALARM_CONFIG_KEY, [])))
        if POMODORO_CONFIG_KEY in data:
            self._cfg.set(POMODORO_CONFIG_KEY, normalize_pomodoros(data.get(POMODORO_CONFIG_KEY, [])))
        if PROACTIVE_COMPANION_CONFIG_KEY in data:
            save_timer = getattr(self, "_proactive_save_timer", None)
            if save_timer is not None and save_timer.isActive():
                save_timer.stop()
            proactive = normalize_proactive_companion(data.get(PROACTIVE_COMPANION_CONFIG_KEY, {}))
            self._cfg.set(PROACTIVE_COMPANION_CONFIG_KEY, proactive)
            self._loading_proactive_controls = True
            try:
                if hasattr(self, "_proactive_enabled_switch"):
                    self._proactive_enabled_switch.setChecked(bool(proactive.get("enabled", False)))
                if hasattr(self, "_proactive_character_combo"):
                    self._fill_reminder_character_combo(self._proactive_character_combo, proactive.get("character", ""))
            finally:
                self._loading_proactive_controls = False
        if PROACTIVE_CARE_POLICY_CONFIG_KEY in data:
            policy = normalize_proactive_care_policy({**self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {}),
                                                      **self._editable_policy(data[PROACTIVE_CARE_POLICY_CONFIG_KEY])})
            self._cfg.adopt_committed({PROACTIVE_CARE_POLICY_CONFIG_KEY: policy})
            self._load_care_policy_controls()
            if hasattr(self, "_screen_awareness_interval"):
                self._load_screen_awareness_controls()
        if REMINDER_DISPLAY_MODE_KEY in data:
            mode = normalize_display_mode(data.get(REMINDER_DISPLAY_MODE_KEY, DISPLAY_MODE_FLOATING))
            self._cfg.set(REMINDER_DISPLAY_MODE_KEY, mode)
            if hasattr(self, "_reminder_display_mode"):
                for index in range(self._reminder_display_mode.count()):
                    if self._reminder_display_mode.itemData(index) == mode:
                        self._reminder_display_mode.setCurrentIndex(index)
                        break
        if hasattr(self, "_alarm_list_layout"):
            self._refresh_reminder_lists()

    def _reminder_settings_data(self) -> dict:
        if not self._cfg:
            return {
                ALARM_CONFIG_KEY: [],
                POMODORO_CONFIG_KEY: [],
                PROACTIVE_COMPANION_CONFIG_KEY: normalize_proactive_companion({}),
                REMINDER_DISPLAY_MODE_KEY: DISPLAY_MODE_FLOATING,
            }
        return {
            ALARM_CONFIG_KEY: normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, [])),
            POMODORO_CONFIG_KEY: normalize_pomodoros(self._cfg.get(POMODORO_CONFIG_KEY, [])),
            PROACTIVE_COMPANION_CONFIG_KEY: normalize_proactive_companion(self._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY, {})),
            REMINDER_DISPLAY_MODE_KEY: normalize_display_mode(self._cfg.get(REMINDER_DISPLAY_MODE_KEY, DISPLAY_MODE_FLOATING)),
        }

    @config_action
    def _save_reminder_config(self, show_info: bool = True, emit_update: bool = True) -> bool:
        if not self._cfg or not hasattr(self, "_reminder_display_mode"):
            return True
        save_timer = getattr(self, "_proactive_save_timer", None)
        if save_timer is not None and save_timer.isActive():
            save_timer.stop()
        self._sync_proactive_config_from_ui()
        mode = self._reminder_display_mode.itemData(self._reminder_display_mode.currentIndex()) or DISPLAY_MODE_FLOATING
        self._cfg.set(REMINDER_DISPLAY_MODE_KEY, normalize_display_mode(mode))
        self._cfg.set(ALARM_CONFIG_KEY, normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, [])))
        self._cfg.set(POMODORO_CONFIG_KEY, normalize_pomodoros(self._cfg.get(POMODORO_CONFIG_KEY, [])))
        self._cfg.set(PROACTIVE_COMPANION_CONFIG_KEY, normalize_proactive_companion(self._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY, {})))
        try:
            if not self._config_save_deferred():
                yield commit_settings(self)
            if emit_update:
                self.settings_changed.emit(SavedValues(self._reminder_settings_data()))
            if show_info:
                InfoBar.success(
                    _tr("SettingsWindow.reminder_saved_title", default="提醒设置已保存"),
                    _tr("SettingsWindow.reminder_saved_content", default="闹钟和番茄钟调度已更新。"),
                    duration=2000,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )
            return True
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.reminder_failed_title", default="提醒设置保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    @config_action
    def _add_alarm_from_form(self):
        if not self._cfg:
            return
        repeat_days = self._alarm_repeat_days_from_form()
        if self._alarm_repeat_combo.itemData(self._alarm_repeat_combo.currentIndex()) == "custom" and not repeat_days:
            InfoBar.warning(
                _tr("SettingsWindow.alarm_repeat_empty_title", default="请选择重复日期"),
                _tr("SettingsWindow.alarm_repeat_empty_content", default="自定义重复至少需要选择一天。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        alarm = create_alarm(
            self._alarm_time_edit.time().toString("HH:mm"),
            repeat_days,
            self._alarm_description.text().strip(),
            self._selected_reminder_character(self._alarm_character_combo),
        )
        alarms = normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, []))
        alarms.append(alarm)
        self._cfg.set(ALARM_CONFIG_KEY, alarms)
        if not (yield self._save_reminder_config(show_info=False, emit_update=True)):
            return False
        self._alarm_description.clear()
        self._refresh_reminder_lists()
        InfoBar.success(
            _tr("SettingsWindow.alarm_added_title", default="闹钟已添加"),
            _tr("SettingsWindow.alarm_added_content", default="到点后会由所选角色生成提醒。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
        return True

    @config_action
    def _add_pomodoro_from_form(self):
        if not self._cfg:
            return
        pomodoro = create_pomodoro(
            self._pomodoro_repeat_count.value(),
            self._pomodoro_description.text().strip(),
            self._selected_reminder_character(self._pomodoro_character_combo),
        )
        pomodoros = normalize_pomodoros(self._cfg.get(POMODORO_CONFIG_KEY, []))
        pomodoros.append(pomodoro)
        self._cfg.set(POMODORO_CONFIG_KEY, pomodoros)
        if not (yield self._save_reminder_config(show_info=False, emit_update=True)):
            return False
        self._pomodoro_description.clear()
        self._refresh_reminder_lists()
        InfoBar.success(
            _tr("SettingsWindow.pomodoro_added_title", default="番茄钟已启动"),
            _tr("SettingsWindow.pomodoro_added_content", default="25 分钟专注计时已经开始。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
        return True

    def _delete_alarm(self, alarm_id: str):
        if not self._cfg:
            return
        alarms = [alarm for alarm in normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, [])) if alarm.get("id") != alarm_id]
        self._cfg.set(ALARM_CONFIG_KEY, alarms)
        self._save_reminder_config(show_info=False, emit_update=True)
        self._refresh_reminder_lists()

    def _toggle_alarm_enabled(self, alarm_id: str, enabled: bool):
        if not self._cfg:
            return
        alarms = normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, []))
        for alarm in alarms:
            if alarm.get("id") == alarm_id:
                alarm["enabled"] = bool(enabled)
                alarm["next_at"] = ""
                break
        self._cfg.set(ALARM_CONFIG_KEY, normalize_alarms(alarms))
        self._save_reminder_config(show_info=False, emit_update=True)
        self._refresh_reminder_lists()

    def _delete_pomodoro(self, pomodoro_id: str):
        if not self._cfg:
            return
        pomodoros = [
            pomodoro for pomodoro in normalize_pomodoros(self._cfg.get(POMODORO_CONFIG_KEY, []))
            if pomodoro.get("id") != pomodoro_id
        ]
        self._cfg.set(POMODORO_CONFIG_KEY, pomodoros)
        self._save_reminder_config(show_info=False, emit_update=True)
        self._refresh_reminder_lists()

    def _refresh_reminder_lists(self):
        if not hasattr(self, "_alarm_list_layout") or not self._cfg:
            return
        self._clear_layout(self._alarm_list_layout)
        alarms = normalize_alarms(self._cfg.get(ALARM_CONFIG_KEY, []))
        if not alarms:
            self._alarm_list_layout.addWidget(self._empty_reminder_label(
                _tr("SettingsWindow.alarm_empty", default="还没有闹钟。"),
                self._alarm_list_widget,
            ))
        else:
            for alarm in alarms:
                self._alarm_list_layout.addWidget(self._alarm_row(alarm))
        self._alarm_list_layout.addStretch()

        self._clear_layout(self._pomodoro_list_layout)
        pomodoros = normalize_pomodoros(self._cfg.get(POMODORO_CONFIG_KEY, []))
        if not pomodoros:
            self._pomodoro_list_layout.addWidget(self._empty_reminder_label(
                _tr("SettingsWindow.pomodoro_empty", default="还没有运行中的番茄钟。"),
                self._pomodoro_list_widget,
            ))
        else:
            for pomodoro in pomodoros:
                self._pomodoro_list_layout.addWidget(self._pomodoro_row(pomodoro))
        self._pomodoro_list_layout.addStretch()

        if hasattr(self, "_proactive_list_layout"):
            self._loading_proactive_controls = True
            try:
                self._clear_layout(self._proactive_list_layout)
                proactive = normalize_proactive_companion(self._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY, {}))
                self._proactive_item_widgets = {}
                for item in proactive.get("items", []):
                    row = self._proactive_row(item)
                    self._proactive_list_layout.addWidget(row)
                self._proactive_list_layout.addStretch()
            finally:
                self._loading_proactive_controls = False

    @staticmethod
    def _reminder_row(parent, title, description):
        row = AdaptiveRow(parent, breakpoint=495, spacing=10)
        row.setObjectName("reminderRow")
        row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row.row.setContentsMargins(12, 10, 12, 10)
        text = QVBoxLayout()
        text.setSpacing(3)
        heading = StrongBodyLabel(row)
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        heading.setText(title)
        text.addWidget(heading)
        # Long URLs in user descriptions need break opportunities for Qt's
        # height-for-width calculation. Keep the stored and spoken text intact.
        wrapped = re.sub(r"([!-~]{16})(?=[!-~])", r"\1" + "\u200b", description)
        subtitle = setting_hint(wrapped, row)
        if wrapped != description:
            subtitle.setAccessibleName(description)
        text.addWidget(subtitle)
        row.row.addLayout(text, 1)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addStretch()
        row.row.addLayout(actions)
        return row, actions, subtitle

    @staticmethod
    def _add_reminder_delete_button(row, actions, title, callback):
        button = PushButton(FluentIcon.DELETE, _tr("SettingsWindow.memory_delete"), row)
        button.setAccessibleName(f"{button.text()} · {title}")
        button.setFixedHeight(36)
        button.clicked.connect(callback)
        actions.addWidget(button)

    def _alarm_row(self, alarm: dict) -> QWidget:
        desc = alarm.get("description", "") or _tr("SettingsWindow.alarm_no_description")
        character = alarm.get("character", "")
        display = self._model_manager.get_display_name(character) if character else _tr("SettingsWindow.reminder_default_character")
        title = f"{alarm.get('time', '--:--')}  {repeat_days_label(alarm.get('repeat_days', []))}"
        details = f"{desc} · {display} · {self._alarm_schedule_label(alarm)}"
        row, actions, _ = self._reminder_row(self._alarm_list_widget, title, details)
        enabled = SwitchButton(row)
        _label_control(enabled, title, details)
        enabled.setChecked(bool(alarm.get("enabled", True)))
        enabled.checkedChanged.connect(lambda checked: self._toggle_alarm_enabled(alarm.get("id", ""), checked))
        actions.addWidget(enabled)
        self._add_reminder_delete_button(row, actions, title, lambda: self._delete_alarm(alarm.get("id", "")))
        return row

    def _alarm_schedule_label(self, alarm: dict) -> str:
        if not alarm.get("enabled", True):
            return _tr("SettingsWindow.alarm_finished", default="已提醒") if alarm.get("last_triggered_at") else _tr("SettingsWindow.alarm_disabled", default="未启用")
        next_at = self._format_reminder_time(alarm.get("next_at", ""))
        if not next_at:
            return _tr("SettingsWindow.alarm_not_scheduled", default="未安排")
        if alarm.get("repeat_days"):
            return _tr("SettingsWindow.alarm_next_at", default="下次 {time}").format(time=next_at)
        return _tr("SettingsWindow.alarm_once_at", default="提醒时间 {time}").format(time=next_at)

    def _pomodoro_row(self, pomodoro: dict) -> QWidget:
        desc = pomodoro.get("description", "") or _tr("SettingsWindow.pomodoro_no_description")
        character = pomodoro.get("character", "")
        display = self._model_manager.get_display_name(character) if character else _tr("SettingsWindow.reminder_default_character")
        title = _tr(
            "SettingsWindow.pomodoro_row_title", status=pomodoro_phase_label(pomodoro.get("phase", "focus")),
            done=pomodoro.get("completed_focus_count", 0), total=pomodoro.get("repeat_count", 1),
        )
        details = _tr(
            "SettingsWindow.pomodoro_row_subtitle", desc=desc, character=display,
            time=self._format_reminder_time(pomodoro.get("next_at", "")) or _tr("SettingsWindow.pomodoro_ended"),
        )
        row, actions, _ = self._reminder_row(self._pomodoro_list_widget, title, details)
        self._add_reminder_delete_button(row, actions, title, lambda: self._delete_pomodoro(pomodoro.get("id", "")))
        return row

    def _proactive_row(self, item: dict) -> QWidget:
        title = self._proactive_item_title(item)
        details = self._proactive_schedule_label(item)
        row, actions, subtitle = self._reminder_row(self._proactive_list_widget, title, details)
        item_id = str(item.get("id") or "")
        enabled = SwitchButton(row)
        _label_control(enabled, title, details)
        enabled.setChecked(bool(item.get("enabled", True)))
        enabled.checkedChanged.connect(lambda checked: self._set_proactive_item_enabled(item_id, checked))
        actions.addWidget(enabled)
        if item.get("schedule_type") == "interval":
            primary = SpinBox(row)
            primary.setRange(10, 480)
            primary.setSingleStep(10)
            primary.setValue(int(item.get("interval_minutes") or 60))
            primary.setSuffix(_tr("SettingsWindow.proactive_minutes_suffix"))
            primary.valueChanged.connect(lambda: self._on_proactive_item_control_changed(item_id))
        else:
            primary = TimeEdit(row)
            primary.setDisplayFormat("HH:mm")
            primary.setTime(QTime.fromString(str(item.get("time") or "08:30"), "HH:mm"))
            primary.timeChanged.connect(lambda: self._on_proactive_item_control_changed(item_id))
        primary.setAccessibleName(title)
        primary.setCustomFocusedBorderColor("#54595f", "#c2c6cb")
        primary.setFixedSize(156, 36)
        primary.setEnabled(enabled.isChecked())
        actions.addWidget(primary)
        self._proactive_item_widgets[item_id] = {
            "enabled": enabled,
            "primary": primary,
            "subtitle": subtitle,
            "schedule_type": item.get("schedule_type", "daily"),
            "active_start": item.get("active_start", "09:00"),
            "active_end": item.get("active_end", "22:00"),
        }
        return row

    def _proactive_schedule_label(self, item: dict) -> str:
        if item.get("schedule_type") == "interval":
            return _tr(
                "SettingsWindow.proactive_interval_label",
                default="每 {minutes} 分钟 · {start}-{end}",
                minutes=item.get("interval_minutes", 60),
                start=item.get("active_start", "09:00"),
                end=item.get("active_end", "22:00"),
            )
        return _tr("SettingsWindow.proactive_daily_label", default="每天 {time}", time=item.get("time", ""))

    def _proactive_item_title(self, item: dict) -> str:
        item_id = str(item.get("id") or item.get("kind") or "").strip()
        return _tr(
            f"SettingsWindow.proactive_{item_id}_title",
            default=str(item.get("title") or item_id),
        )

    def _set_proactive_item_enabled(self, item_id: str, enabled: bool):
        widgets = getattr(self, "_proactive_item_widgets", {}).get(str(item_id or ""))
        if widgets:
            widgets["primary"].setEnabled(bool(enabled))
        self._on_proactive_item_control_changed(item_id)

    def _on_proactive_global_enabled_changed(self, _checked: bool):
        if getattr(self, "_loading_proactive_controls", False):
            return
        if _checked:
            self._proactive_group.setExpanded(True)
        self._schedule_proactive_save()

    def _on_proactive_item_control_changed(self, item_id: str):
        if getattr(self, "_loading_proactive_controls", False):
            return
        if not self._cfg:
            return
        self._update_proactive_row_preview(item_id)
        self._schedule_proactive_save()

    def _schedule_proactive_save(self):
        if getattr(self, "_loading_proactive_controls", False):
            return
        if not self._cfg:
            return
        timer = getattr(self, "_proactive_save_timer", None)
        if timer is None:
            self._save_proactive_controls_now()
            return
        timer.start(350)

    @config_action
    def _save_proactive_controls_now(self):
        if getattr(self, "_loading_proactive_controls", False):
            return
        if not self._cfg:
            return
        self._sync_proactive_config_from_ui()
        try:
            yield commit_settings(self)
        except Exception as exc:
            InfoBar.error(
                _tr("SettingsWindow.reminder_failed_title", default="提醒设置保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        self.settings_changed.emit(SavedValues(self._reminder_settings_data()))

    def _update_proactive_row_preview(self, item_id: str):
        widgets = getattr(self, "_proactive_item_widgets", {}).get(str(item_id or ""))
        if not widgets:
            return
        item = {
            "schedule_type": widgets.get("schedule_type", "daily"),
        }
        primary = widgets["primary"]
        if item["schedule_type"] == "interval":
            item["interval_minutes"] = int(primary.value())
            item["active_start"] = widgets["active_start"]
            item["active_end"] = widgets["active_end"]
        else:
            item["time"] = primary.time().toString("HH:mm")
        subtitle = widgets.get("subtitle")
        if subtitle is not None:
            subtitle.setText(self._proactive_schedule_label(item))
            widgets["enabled"].setAccessibleDescription(subtitle.text())

    def _sync_proactive_config_from_ui(self):
        if not self._cfg or not hasattr(self, "_proactive_enabled_switch"):
            return
        proactive = normalize_proactive_companion(self._cfg.get(PROACTIVE_COMPANION_CONFIG_KEY, {}))
        item_by_id = {str(item.get("id") or ""): item for item in proactive.get("items", [])}
        for item_id, widgets in getattr(self, "_proactive_item_widgets", {}).items():
            item = item_by_id.get(item_id)
            if not item:
                continue
            item["enabled"] = bool(widgets["enabled"].isChecked())
            primary = widgets["primary"]
            if item.get("schedule_type") == "interval":
                item["interval_minutes"] = int(primary.value())
            else:
                item["time"] = primary.time().toString("HH:mm")
            item["next_at"] = ""
        proactive["enabled"] = bool(self._proactive_enabled_switch.isChecked())
        proactive["character"] = self._selected_reminder_character(self._proactive_character_combo)
        self._cfg.set(PROACTIVE_COMPANION_CONFIG_KEY, normalize_proactive_companion(proactive))

    def _load_care_policy_controls(self):
        if not self._cfg or not hasattr(self, "_care_policy_enabled") or getattr(self, "_keep_screen_draft", False):
            return
        policy = normalize_proactive_care_policy(self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {}))
        self._loading_proactive_controls = True
        try:
            self._care_policy_enabled.setChecked(bool(policy.get("enabled", True)))
            self._care_policy_quiet_enabled.setChecked(bool(policy.get("quiet_hours_enabled", False)))
            self._care_policy_quiet_start.setTime(QTime.fromString(str(policy.get("quiet_start") or "23:30"), "HH:mm"))
            self._care_policy_quiet_end.setTime(QTime.fromString(str(policy.get("quiet_end") or "08:00"), "HH:mm"))
            rules = policy.get("state_rules", {}) if isinstance(policy.get("state_rules"), dict) else {}
            for state, widgets in getattr(self, "_care_policy_rule_widgets", {}).items():
                rule = rules.get(state, {}) if isinstance(rules.get(state, {}), dict) else {}
                self._set_combo_data(widgets["mode"], rule.get("mode", "normal"))
                self._set_combo_data(widgets["cooldown_multiplier"], float(rule.get("cooldown_multiplier", 1.0) or 1.0))
                widgets["allow_screen_awareness"].setChecked(bool(rule.get("allow_screen_awareness", True)))
                widgets["allow_lifestyle_reminders"].setChecked(bool(rule.get("allow_lifestyle_reminders", True)))
        finally:
            self._loading_proactive_controls = False

    def _schedule_care_save(self, *_):
        if getattr(self, "_loading_proactive_controls", False):
            return
        timer = getattr(self, "_care_draft_timer", None)
        if timer is None:
            timer = self._care_draft_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._request_screen_save({
                PROACTIVE_CARE_POLICY_CONFIG_KEY: self._care_policy_draft(),
                "screen_awareness_interval_minutes": self._screen_awareness_interval.value(),
            }))
        timer.start(350)

    def _care_policy_draft(self):
        current = normalize_proactive_care_policy(self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {}))
        shared_interval = (
            int(self._screen_awareness_interval.value())
            if hasattr(self, "_screen_awareness_interval")
            else int(current.get("global_cooldown_minutes", 30) or 30)
        )
        policy = {
            "enabled": bool(self._care_policy_enabled.isChecked()),
            "global_cooldown_minutes": shared_interval,
            "quiet_hours_enabled": bool(self._care_policy_quiet_enabled.isChecked()),
            "quiet_start": self._care_policy_quiet_start.time().toString("HH:mm"),
            "quiet_end": self._care_policy_quiet_end.time().toString("HH:mm"),
            "state_rules": {},
        }
        for state, widgets in getattr(self, "_care_policy_rule_widgets", {}).items():
            policy["state_rules"][state] = {
                "mode": widgets["mode"].itemData(widgets["mode"].currentIndex()) or "normal",
                "cooldown_multiplier": widgets["cooldown_multiplier"].itemData(widgets["cooldown_multiplier"].currentIndex()) or 1.0,
                "allow_screen_awareness": bool(widgets["allow_screen_awareness"].isChecked()),
                "allow_lifestyle_reminders": bool(widgets["allow_lifestyle_reminders"].isChecked()),
            }
        return self._editable_policy(policy)

    def _empty_reminder_label(self, text: str, parent: QWidget) -> QLabel:
        return setting_hint(text, parent)

    def _format_reminder_time(self, value: str) -> str:
        dt = parse_iso_datetime(value)
        if not dt:
            return ""
        return dt.strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
            elif child_layout is not None:
                ReminderPageMixin._clear_layout(child_layout)

    def _style_reminder_page(self, page: QWidget):
        dark = isDarkTheme()
        fill = "rgba(255, 255, 255, 9)" if dark else "rgba(0, 0, 0, 7)"
        border = "rgba(255, 255, 255, 18)" if dark else "rgba(0, 0, 0, 18)"
        page.setStyleSheet(f"""
            QWidget#reminderRow {{
                background: {fill};
                border: 1px solid {border};
                border-radius: 8px;
            }}
        """)
