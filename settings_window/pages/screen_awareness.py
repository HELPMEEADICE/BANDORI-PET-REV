import uuid

from settings_window.constants import *
from settings_window.widgets import *
from settings_window.workers import *
from bandori_core.proactive_care_policy import editable_care_policy
from bandori_platform.screen_awareness_config import (
    SCREEN_AWARENESS_CONFIG_KEYS, SCREEN_RECEIVER_KEYS, normalize_screen_patch,
    clamp_screen_awareness_interval,
    clamp_screen_awareness_screenshot_width,
)


SCREEN_COMMIT_KEYS = frozenset((*SCREEN_AWARENESS_CONFIG_KEYS, *SCREEN_RECEIVER_KEYS, PROACTIVE_CARE_POLICY_CONFIG_KEY))
_RECEIPT_DELAYS_MS = (1500, 3000, 6000, 6500)


class ScreenAwarenessPageMixin:
    def _screen_awareness_ready(self) -> bool:
        return bool(self._cfg) and hasattr(self, "_screen_awareness_enabled")

    def _build_screen_awareness_section(self, parent: QWidget) -> QWidget:
        screen_panel = QWidget(parent)
        screen_panel.setObjectName("screenAwarenessPanel")
        screen_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        screen_layout = QVBoxLayout(screen_panel)
        screen_layout.setContentsMargins(18, 16, 18, 16)
        screen_layout.setSpacing(12)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = _wrap_label(StrongBodyLabel(_tr("SettingsWindow.screen_awareness_title"), screen_panel))
        title.setObjectName("settingsCardTitle")
        titles.addWidget(title)
        hint = _wrap_label(BodyLabel(_tr("SettingsWindow.screen_awareness_hint"), screen_panel))
        hint.setObjectName("screenAwarenessHint")
        titles.addWidget(hint)
        header.addLayout(titles, 1)
        self._screen_awareness_enabled = SwitchButton(screen_panel)
        header.addWidget(self._screen_awareness_enabled)
        screen_layout.addLayout(header)

        self._screen_status_banner = QWidget(screen_panel)
        self._screen_status_banner.setObjectName("screenStatusBanner")
        self._screen_status_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        status_layout = QVBoxLayout(self._screen_status_banner)
        status_layout.setContentsMargins(12, 8, 12, 8)
        self._screen_status_label = _wrap_label(BodyLabel(self._screen_status_banner))
        status_layout.addWidget(self._screen_status_label)
        screen_layout.addWidget(self._screen_status_banner)

        form = QGridLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)
        form.setColumnStretch(0, 1)
        form.setColumnStretch(1, 1)

        def add_field(row, column, label, control):
            field = QWidget(screen_panel)
            field.setMinimumWidth(0)
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            field_layout = QVBoxLayout(field)
            field_layout.setContentsMargins(0, 0, 0, 0)
            field_layout.setSpacing(5)
            field_layout.addWidget(_wrap_label(BodyLabel(_tr(label), field)))
            control.setMinimumWidth(0)
            control.setFixedHeight(36)
            control.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            field_layout.addWidget(control)
            form.addWidget(field, row, column)

        self._screen_awareness_character = OpaqueDropDownComboBox(screen_panel)
        add_field(0, 0, "SettingsWindow.screen_awareness_speaker", self._screen_awareness_character)
        self._screen_awareness_interval = SpinBox(screen_panel)
        self._screen_awareness_interval.setRange(5, 120)
        self._screen_awareness_interval.setSuffix(_tr("SettingsWindow.proactive_minutes_suffix"))
        add_field(0, 1, "SettingsWindow.screen_awareness_interval", self._screen_awareness_interval)
        self._screen_awareness_model_mode = OpaqueDropDownComboBox(screen_panel)
        for mode in ("main", "aux"):
            self._screen_awareness_model_mode.addItem(
                _tr("SettingsWindow.screen_awareness_model_mode_" + mode), userData=mode)
        add_field(1, 0, "SettingsWindow.screen_awareness_model_mode", self._screen_awareness_model_mode)
        self._screen_awareness_display_mode = OpaqueDropDownComboBox(screen_panel)
        self._screen_awareness_display_mode.addItem(
            _tr("SettingsWindow.screen_display_bubble", default="桌宠气泡"), userData=DISPLAY_MODE_FLOATING)
        self._screen_awareness_display_mode.addItem(
            _tr("SettingsWindow.reminder_display_system"), userData=DISPLAY_MODE_SYSTEM)
        add_field(1, 1, "SettingsWindow.screen_awareness_display_mode", self._screen_awareness_display_mode)
        screen_layout.addLayout(form)

        self._screen_vision_warning = _wrap_label(BodyLabel(
            _tr("SettingsWindow.screen_aux_missing", default="辅助视觉模型未配置，请到大模型设置中填写连接。"),
            screen_panel))
        self._screen_vision_warning.setObjectName("screenVisionWarning")
        screen_layout.addWidget(self._screen_vision_warning)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self._screen_privacy_label = _wrap_label(BodyLabel(screen_panel))
        self._screen_privacy_label.setObjectName("screenPrivacySummary")
        actions.addWidget(self._screen_privacy_label, 1)
        test_button = PushButton(FluentIcon.PLAY, _tr("SettingsWindow.screen_awareness_test"), screen_panel)
        save_button = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), screen_panel)
        test_button.clicked.connect(self._test_screen_awareness_now)
        save_button.clicked.connect(self._save_screen_awareness_config)
        for button in (test_button, save_button):
            button.setFixedHeight(36)
            actions.addWidget(button)
        screen_layout.addLayout(actions)

        self._screen_options = DisclosureSection(
            _tr("SettingsWindow.screen_advanced_options", default="截图与隐私选项"), screen_panel)
        self._screen_options.setObjectName("screenAdvancedDrawer")
        options = QGridLayout()
        options.setColumnStretch(0, 1)
        options.setHorizontalSpacing(12)
        options.setVerticalSpacing(12)
        self._screen_awareness_max_width = SpinBox(self._screen_options.body)
        self._screen_awareness_max_width.setRange(640, 1920)
        self._screen_awareness_max_width.setSingleStep(160)
        self._screen_awareness_max_width.setFixedHeight(36)
        self._screen_awareness_max_width.setMaximumWidth(180)
        self._screen_awareness_include_process_name = SwitchButton(self._screen_options.body)
        self._screen_awareness_include_window_title = SwitchButton(self._screen_options.body)
        for row, (key, control) in enumerate((
            ("SettingsWindow.screen_awareness_max_width", self._screen_awareness_max_width),
            ("SettingsWindow.screen_awareness_include_process_name", self._screen_awareness_include_process_name),
            ("SettingsWindow.screen_awareness_include_window_title", self._screen_awareness_include_window_title),
        )):
            options.addWidget(_wrap_label(BodyLabel(_tr(key), self._screen_options.body)), row, 0)
            options.addWidget(control, row, 1)
        self._screen_options.body_layout.addLayout(options)
        self._screen_options.body_layout.addWidget(_wrap_label(BodyLabel(
            _tr("ScreenRound.consent"), self._screen_options.body)))
        screen_layout.addWidget(self._screen_options)
        screen_layout.addWidget(self._build_care_policy_panel(screen_panel))

        self._screen_awareness_model_mode.currentIndexChanged.connect(self._update_screen_summary)
        self._screen_awareness_max_width.valueChanged.connect(self._update_screen_summary)
        self._screen_awareness_include_process_name.checkedChanged.connect(self._update_screen_summary)
        self._screen_awareness_include_window_title.checkedChanged.connect(self._update_screen_summary)
        self._load_screen_awareness_controls()
        self._update_screen_summary()
        self._render_screen_status()
        return screen_panel

    def _update_screen_summary(self, *_args):
        mode = self._selected_screen_awareness_model_mode()
        self._screen_privacy_label.setText(_tr("SettingsWindow.screen_privacy_" + mode))
        self._screen_vision_warning.setVisible(
            mode == "aux" and not str(self._cfg.get("llm_aux_model_id", "") if self._cfg else "").strip())
        included = []
        if self._screen_awareness_include_process_name.isChecked():
            included.append(_tr("SettingsWindow.screen_awareness_include_process_name"))
        if self._screen_awareness_include_window_title.isChecked():
            included.append(_tr("SettingsWindow.screen_awareness_include_window_title"))
        self._screen_options.setSummary(
            f"{self._screen_awareness_max_width.value()}px · "
            + " / ".join(included or [_tr("SettingsWindow.screen_metadata_off", default="不附带窗口元信息")]))
        summary = self._screen_options.summary
        summary.setProperty("privacySensitive", self._screen_awareness_include_window_title.isChecked())
        summary.style().unpolish(summary)
        summary.style().polish(summary)

    def apply_screen_status(self, status):
        if not isinstance(status, dict):
            return
        previous = getattr(self, "_screen_status", {})
        if (status.get("epoch", 0), status.get("revision", 0)) <= (previous.get("epoch", -1), previous.get("revision", -1)):
            return
        self._screen_status = status
        if hasattr(self, "_screen_status_label"):
            self._render_screen_status()

    def _render_screen_status(self):
        status = getattr(self, "_screen_status", {})
        code = status.get("code", "waiting")
        message = (_tr("SettingsWindow.screen_awareness_saved_title") if code == "saved"
                   else _tr("ScreenRound." + code, default="操作失败"))
        if status.get("next_at"):
            message += "\n" + _tr("ScreenRound.next", default="下次最早评估（基准间隔、场景冷却与勿扰）：{time}",
                                   time=status["next_at"].replace("T", " "))
        self._screen_status_label.setText(message)
        if hasattr(self, "_screen_status_banner"):
            if code in ("checking", "capture", "aux", "main", "presenting"):
                tone = "running"
            elif code.endswith("_failed") or code.startswith("safety_") or code in (
                "timeout", "config", "vision_unavailable", "empty_output", "invalid_format",
                "notification_unavailable",
            ):
                tone = "error"
            elif code in ("busy", "quiet_hours", "scene", "cooldown", "target", "processing", "cancelling"):
                tone = "warning"
            else:
                tone = "neutral"
            self._screen_status_banner.setProperty("statusTone", tone)
            self._screen_status_banner.style().unpolish(self._screen_status_banner)
            self._screen_status_banner.style().polish(self._screen_status_banner)

    def _apply_screen_awareness_remote_settings(self, data: dict):
        if not isinstance(data, dict) or not self._cfg:
            return
        patch = {key: data[key] for key in (*SCREEN_AWARENESS_CONFIG_KEYS, *SCREEN_RECEIVER_KEYS) if key in data}
        if not patch:
            return
        if (
            "screen_awareness_interval_minutes" in data
            and PROACTIVE_CARE_POLICY_CONFIG_KEY not in data
        ):
            policy = normalize_proactive_care_policy(
                self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {})
            )
            policy["global_cooldown_minutes"] = clamp_screen_awareness_interval(
                data.get("screen_awareness_interval_minutes", 30) or 30
            )
            patch[PROACTIVE_CARE_POLICY_CONFIG_KEY] = policy
        self._cfg.adopt_committed(patch)
        self._load_screen_awareness_controls()
        if getattr(self, "_keep_screen_draft", False):
            self._update_screen_summary()

    def _fill_screen_awareness_character_combo(self, mode: str = "random_visible", selected: str = ""):
        combo = self._screen_awareness_character
        combo.clear()
        combo.addItem(_tr("SettingsWindow.screen_awareness_speaker_random", default="随机当前显示角色"), userData="__random_visible__")
        combo.addItem(_tr("SettingsWindow.screen_awareness_speaker_default", default="默认提醒角色"), userData="__default__")
        for character in self._reminder_characters():
            combo.addItem(self._model_manager.get_display_name(character), userData=character)
        target = "__random_visible__" if mode == "random_visible" else "__default__" if mode == "default" else selected
        for index in range(combo.count()):
            if combo.itemData(index) == target:
                combo.setCurrentIndex(index)
                return
        combo.setCurrentIndex(0)

    def _selected_screen_awareness_character(self) -> tuple[str, str]:
        if not hasattr(self, "_screen_awareness_character") or self._screen_awareness_character.count() <= 0:
            return "random_visible", ""
        value = str(self._screen_awareness_character.itemData(self._screen_awareness_character.currentIndex()) or "").strip()
        if value == "__random_visible__":
            return "random_visible", ""
        if value == "__default__":
            return "default", ""
        return "fixed", value

    def _selected_screen_awareness_model_mode(self) -> str:
        if not hasattr(self, "_screen_awareness_model_mode"):
            return "main"
        mode = str(self._screen_awareness_model_mode.currentData() or "main").strip()
        return "aux" if mode == "aux" else "main"

    def _set_screen_awareness_model_mode(self, mode):
        target = "aux" if str(mode or "").strip() == "aux" else "main"
        for index in range(self._screen_awareness_model_mode.count()):
            if self._screen_awareness_model_mode.itemData(index) == target:
                self._screen_awareness_model_mode.setCurrentIndex(index)
                return
        self._screen_awareness_model_mode.setCurrentIndex(0)

    def _set_screen_awareness_display_mode(self, mode):
        target = normalize_display_mode(mode)
        for index in range(self._screen_awareness_display_mode.count()):
            if self._screen_awareness_display_mode.itemData(index) == target:
                self._screen_awareness_display_mode.setCurrentIndex(index)
                return
        self._screen_awareness_display_mode.setCurrentIndex(0)

    def _load_screen_awareness_controls(self):
        if not self._screen_awareness_ready() or getattr(self, "_keep_screen_draft", False):
            return
        self._screen_awareness_enabled.setChecked(bool(self._cfg.get("screen_awareness_enabled", False)))
        policy = normalize_proactive_care_policy(self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {}))
        shared_interval = clamp_screen_awareness_interval(policy.get(
            "global_cooldown_minutes",
            self._cfg.get("screen_awareness_interval_minutes", 30),
        ) or 30)
        self._screen_awareness_interval.setValue(shared_interval)
        self._fill_screen_awareness_character_combo(
            str(self._cfg.get("screen_awareness_character_mode", "random_visible") or "random_visible"),
            self._cfg.get("screen_awareness_character", ""),
        )
        self._screen_awareness_max_width.setValue(
            clamp_screen_awareness_screenshot_width(
                self._cfg.get("screen_awareness_max_screenshot_width", 1920) or 1920
            )
        )
        self._set_screen_awareness_model_mode(self._cfg.get("screen_awareness_model_mode", "main"))
        self._set_screen_awareness_display_mode(
            self._cfg.get(SCREEN_AWARENESS_DISPLAY_MODE_KEY, DISPLAY_MODE_FLOATING)
        )
        if hasattr(self, "_screen_awareness_include_process_name"):
            self._screen_awareness_include_process_name.setChecked(
                bool(self._cfg.get("screen_awareness_include_process_name", True))
            )
        if hasattr(self, "_screen_awareness_include_window_title"):
            self._screen_awareness_include_window_title.setChecked(
                bool(self._cfg.get("screen_awareness_include_window_title", False))
            )
        if hasattr(self, "_screen_options"):
            self._update_screen_summary()

    def _screen_draft(self):
        mode, character = self._selected_screen_awareness_character()
        return {
            "screen_awareness_enabled": self._screen_awareness_enabled.isChecked(),
            "screen_awareness_interval_minutes": self._screen_awareness_interval.value(),
            "screen_awareness_character_mode": mode,
            "screen_awareness_character": character,
            "screen_awareness_max_screenshot_width": self._screen_awareness_max_width.value(),
            "screen_awareness_model_mode": self._selected_screen_awareness_model_mode(),
            SCREEN_AWARENESS_DISPLAY_MODE_KEY: normalize_display_mode(self._screen_awareness_display_mode.currentData()),
            "screen_awareness_include_process_name": self._screen_awareness_include_process_name.isChecked(),
            "screen_awareness_include_window_title": self._screen_awareness_include_window_title.isChecked(),
            PROACTIVE_CARE_POLICY_CONFIG_KEY: self._care_policy_draft(),
        }

    def _request_screen_save(self, data, *, after=None, failed=None, test=False, finish_apply=False,
                             import_op=None, unknown=None):
        normalize_screen_patch(data)
        if (not import_op or PROACTIVE_CARE_POLICY_CONFIG_KEY in data) and getattr(self, "_care_draft_timer", None):
            self._care_draft_timer.stop()
        op = import_op or uuid.uuid4().hex
        pending = self.__dict__.setdefault("_screen_submissions", {})
        if getattr(self, "_pending_apply_op", None) is not None and not finish_apply:
            self._launched = False
        self._pending_apply_op = op if finish_apply else None
        keys = data.keys() if import_op else SCREEN_COMMIT_KEYS.intersection(data)
        pending[op] = ({k: data[k] for k in keys}, after, failed, finish_apply)

        def check(index):
            if op not in pending:
                return
            if index == len(_RECEIPT_DELAYS_MS) - 1:
                if unknown:
                    unknown()  # Keep this receipt live. A timeout does not prove rejection.
                    return
                self.accept_screen_receipt({"operation": op, "accepted": False, "reason": "timeout"})
                return
            send = getattr(self, "_ipc_output", None)
            if send:
                send("SCREEN_SETTINGS_QUERY\t" + op)  # Never re-send SETTINGS or the paid command.
            if op in pending:
                QTimer.singleShot(_RECEIPT_DELAYS_MS[index + 1], self, lambda: check(index + 1))

        self.settings_changed.emit({**data, "screen_settings_operation": op,
                                    "screen_awareness_test_requested": test})
        if op in pending:
            QTimer.singleShot(_RECEIPT_DELAYS_MS[0], self, lambda: check(0))

    def accept_screen_receipt(self, receipt):
        if not isinstance(receipt.get("accepted"), bool):
            return
        entry = getattr(self, "_screen_submissions", {}).pop(receipt.get("operation"), None)
        if entry is None:
            return
        patch, after, failed, finish_apply = entry
        current_apply = finish_apply and receipt["operation"] == self._pending_apply_op
        if current_apply:
            self._pending_apply_op = None
        if not receipt.get("accepted"):
            if finish_apply and not current_apply:
                return
            reason = receipt.get("reason", "rejected" if receipt["operation"].startswith("import:") else "save_failed")
            if failed:
                failed(reason)
            else:
                if current_apply:
                    self._launched = False
                if reason == "timeout" or current_apply:
                    InfoBar.error(_tr("SettingsWindow.apply_failed_title"), _tr("ScreenRound." + reason),
                                  duration=4500, position=InfoBarPosition.TOP, parent=self)
            return
        # A queried older receipt may arrive after a newer acknowledged edit.
        version = receipt.get("epoch", 0), receipt.get("sequence", 0)
        versions = self.__dict__.setdefault("_screen_versions", {})
        patch = {key: value for key, value in patch.items() if version >= versions.get(key, (0, 0))}
        versions.update(dict.fromkeys(patch, version))
        if receipt["operation"].startswith("import:"):
            after(patch.keys())  # Import reads accepted values, including writer-private profile fields.
            return
        if PROACTIVE_CARE_POLICY_CONFIG_KEY in patch:
            patch[PROACTIVE_CARE_POLICY_CONFIG_KEY] = {
                **self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {}), **patch[PROACTIVE_CARE_POLICY_CONFIG_KEY]}
        self._cfg.adopt_committed(patch)
        if after:
            after()
        elif current_apply:
            self._finish_apply()

    def _screen_awareness_settings_data(self) -> dict:
        if self._cfg:
            return {
                "screen_awareness_enabled": bool(self._cfg.get("screen_awareness_enabled", False)),
                "screen_awareness_interval_minutes": clamp_screen_awareness_interval(
                    self._cfg.get("screen_awareness_interval_minutes", 30) or 30
                ),
                "screen_awareness_character_mode": str(self._cfg.get("screen_awareness_character_mode", "random_visible") or "random_visible"),
                "screen_awareness_character": str(self._cfg.get("screen_awareness_character", "") or ""),
                "screen_awareness_max_screenshot_width": clamp_screen_awareness_screenshot_width(
                    self._cfg.get("screen_awareness_max_screenshot_width", 1920) or 1920
                ),
                "screen_awareness_model_mode": str(self._cfg.get("screen_awareness_model_mode", "main") or "main"),
                "screen_awareness_include_process_name": bool(self._cfg.get("screen_awareness_include_process_name", True)),
                "screen_awareness_include_window_title": bool(self._cfg.get("screen_awareness_include_window_title", False)),
                SCREEN_AWARENESS_DISPLAY_MODE_KEY: normalize_display_mode(
                    self._cfg.get(SCREEN_AWARENESS_DISPLAY_MODE_KEY, DISPLAY_MODE_FLOATING)
                ),
                PROACTIVE_CARE_POLICY_CONFIG_KEY: editable_care_policy(
                    self._cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY, {})
                ),
            }
        return {
            "screen_awareness_enabled": False,
            "screen_awareness_interval_minutes": 30,
            "screen_awareness_character_mode": "random_visible",
            "screen_awareness_character": "",
            "screen_awareness_max_screenshot_width": 1920,
            "screen_awareness_model_mode": "main",
            "screen_awareness_include_process_name": True,
            "screen_awareness_include_window_title": False,
            SCREEN_AWARENESS_DISPLAY_MODE_KEY: DISPLAY_MODE_FLOATING,
            PROACTIVE_CARE_POLICY_CONFIG_KEY: editable_care_policy({}),
        }

    def _save_screen_awareness_config(self):
        self._request_screen_save(self._screen_draft())

    def _test_screen_awareness_now(self):
        if not self._screen_awareness_ready():
            return
        if not self._screen_awareness_enabled.isChecked():
            InfoBar.warning(
                _tr("SettingsWindow.screen_awareness_test_disabled_title", default="请先开启屏幕感知"),
                _tr("SettingsWindow.screen_awareness_test_disabled_content", default="开启后才能立即执行一次截图分析测试。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        self._request_screen_save(self._screen_draft(), test=True)
