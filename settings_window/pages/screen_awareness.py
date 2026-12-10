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
        screen_layout.setContentsMargins(16, 14, 16, 14)
        screen_layout.setSpacing(10)

        screen_header = QHBoxLayout()
        screen_header.setContentsMargins(0, 0, 0, 0)
        screen_title_col = QVBoxLayout()
        screen_title_col.setContentsMargins(0, 0, 0, 0)
        screen_title_col.setSpacing(2)
        screen_title = _wrap_label(StrongBodyLabel(
            _tr("SettingsWindow.screen_awareness_title", default="屏幕感知主动搭话"),
            screen_panel,
        ))
        screen_title_col.addWidget(screen_title)
        screen_hint = _wrap_label(BodyLabel(_tr(
            "SettingsWindow.screen_awareness_hint",
            default="主模型可以直接看屏幕，也可以先由辅助模型读取内容，再交给主模型自然搭话。",
        ), screen_panel))
        screen_hint.setObjectName("screenAwarenessHint")
        screen_title_col.addWidget(screen_hint)
        screen_header.addLayout(screen_title_col, 1)
        self._screen_awareness_enabled = SwitchButton(screen_panel)
        screen_header.addWidget(self._screen_awareness_enabled)
        screen_layout.addLayout(screen_header)

        screen_form = QGridLayout()
        screen_form.setHorizontalSpacing(12)
        screen_form.setVerticalSpacing(10)
        screen_form.setColumnStretch(0, 1)
        screen_form.setColumnStretch(1, 1)

        def add_field(row: int, column: int, label_text: str, control: QWidget):
            field = QWidget(screen_panel)
            field.setMinimumWidth(0)
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            field_layout = QVBoxLayout(field)
            field_layout.setContentsMargins(0, 0, 0, 0)
            field_layout.setSpacing(5)
            field_layout.addWidget(_wrap_label(BodyLabel(label_text, field)))
            control.setMinimumWidth(0)
            control.setSizePolicy(QSizePolicy.Policy.Expanding, control.sizePolicy().verticalPolicy())
            field_layout.addWidget(control)
            screen_form.addWidget(field, row, column)

        self._screen_awareness_interval = SpinBox(screen_panel)
        self._screen_awareness_interval.setRange(5, 120)
        self._screen_awareness_interval.setValue(30)
        self._screen_awareness_interval.setSuffix(_tr("SettingsWindow.proactive_minutes_suffix", default=" 分钟"))
        self._screen_awareness_interval.setFixedHeight(34)
        add_field(
            0,
            0,
            _tr("SettingsWindow.screen_awareness_interval", default="主动开口间隔"),
            self._screen_awareness_interval,
        )

        self._screen_awareness_character = OpaqueDropDownComboBox(screen_panel)
        self._screen_awareness_character.setFixedHeight(34)
        add_field(
            0,
            1,
            _tr("SettingsWindow.screen_awareness_speaker", default="说话角色"),
            self._screen_awareness_character,
        )

        self._screen_awareness_max_width = SpinBox(screen_panel)
        self._screen_awareness_max_width.setRange(640, 1920)
        self._screen_awareness_max_width.setSingleStep(160)
        self._screen_awareness_max_width.setValue(1920)
        self._screen_awareness_max_width.setFixedHeight(34)
        add_field(
            1,
            0,
            _tr("SettingsWindow.screen_awareness_max_width", default="截图最长边"),
            self._screen_awareness_max_width,
        )

        self._screen_awareness_model_mode = OpaqueDropDownComboBox(screen_panel)
        self._screen_awareness_model_mode.addItem(
            _tr("SettingsWindow.screen_awareness_model_mode_main", default="主模型直接识别"),
            userData="main",
        )
        self._screen_awareness_model_mode.addItem(
            _tr("SettingsWindow.screen_awareness_model_mode_aux", default="辅助模型读取后交给主模型"),
            userData="aux",
        )
        self._screen_awareness_model_mode.setFixedHeight(34)
        add_field(
            1,
            1,
            _tr("SettingsWindow.screen_awareness_model_mode", default="屏幕读取方式"),
            self._screen_awareness_model_mode,
        )

        self._screen_awareness_display_mode = OpaqueDropDownComboBox(screen_panel)
        self._screen_awareness_display_mode.addItem(
            _tr("SettingsWindow.reminder_display_floating", default="悬浮窗显示"),
            userData=DISPLAY_MODE_FLOATING,
        )
        self._screen_awareness_display_mode.addItem(
            _tr("SettingsWindow.reminder_display_system", default="系统通知提醒"),
            userData=DISPLAY_MODE_SYSTEM,
        )
        self._screen_awareness_display_mode.setFixedHeight(34)
        add_field(
            2,
            0,
            _tr("SettingsWindow.screen_awareness_display_mode", default="提醒展示方式"),
            self._screen_awareness_display_mode,
        )

        screen_form.addWidget(BodyLabel(_tr(
            "SettingsWindow.screen_awareness_include_process_name",
            default="???????",
        ), screen_panel), 3, 0)
        self._screen_awareness_include_process_name = SwitchButton(screen_panel)
        screen_form.addWidget(self._screen_awareness_include_process_name, 3, 1)

        screen_form.addWidget(BodyLabel(_tr(
            "SettingsWindow.screen_awareness_include_window_title",
            default="??????",
        ), screen_panel), 3, 2)
        self._screen_awareness_include_window_title = SwitchButton(screen_panel)
        screen_form.addWidget(self._screen_awareness_include_window_title, 3, 3)

        test_screen_btn = PushButton(FluentIcon.PLAY, _tr("SettingsWindow.screen_awareness_test", default="立即测试"), screen_panel)
        test_screen_btn.setFixedHeight(34)
        test_screen_btn.clicked.connect(self._test_screen_awareness_now)
        save_screen_btn = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_save"), screen_panel)
        save_screen_btn.setFixedHeight(34)
        save_screen_btn.clicked.connect(self._save_screen_awareness_config)
        action_field = QWidget(screen_panel)
        action_field.setMinimumWidth(0)
        action_field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        action_layout = QHBoxLayout(action_field)
        action_layout.setContentsMargins(0, 24, 0, 0)
        action_layout.setSpacing(8)
        test_screen_btn.setMinimumWidth(0)
        save_screen_btn.setMinimumWidth(0)
        action_layout.addWidget(test_screen_btn, 1)
        action_layout.addWidget(save_screen_btn, 1)
        screen_form.addWidget(action_field, 2, 1)
        screen_layout.addLayout(screen_form)
        self._screen_status_label = _wrap_label(BodyLabel(screen_panel))
        screen_layout.addWidget(self._screen_status_label)
        self._render_screen_status()
        screen_layout.addWidget(_wrap_label(BodyLabel(_tr("ScreenRound.consent", default=(
            "保存不会立即截图。立即测试会先保存，再按所选路线付费调用模型。直接识别发送原图给主模型；"
            "辅助路线只给辅助模型原图，主模型收到摘要。关闭标题和进程名不会遮盖截图。临时气泡不需要开启常驻输入窗。"
        )), screen_panel)))
        screen_layout.addWidget(self._build_care_policy_panel(screen_panel))

        self._load_screen_awareness_controls()
        return screen_panel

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

    def _apply_screen_awareness_remote_settings(self, data: dict):
        if not isinstance(data, dict) or not self._cfg:
            return
        if not any(key in data for key in SCREEN_AWARENESS_CONFIG_KEYS):
            return
        patch = {key: data[key] for key in SCREEN_AWARENESS_CONFIG_KEYS if key in data}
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

    def _request_screen_save(self, data, *, after=None, failed=None, test=False, finish_apply=False):
        normalize_screen_patch(data)
        if getattr(self, "_care_draft_timer", None):
            self._care_draft_timer.stop()
        op = uuid.uuid4().hex
        pending = self.__dict__.setdefault("_screen_submissions", {})
        if getattr(self, "_pending_apply_op", None) is not None and not finish_apply:
            self._launched = False
        self._pending_apply_op = op if finish_apply else None
        pending[op] = ({k: v for k, v in data.items() if k in SCREEN_COMMIT_KEYS}, after, failed, finish_apply)

        def check(index):
            if op not in pending:
                return
            if index == len(_RECEIPT_DELAYS_MS) - 1:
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
            reason = receipt.get("reason", "save_failed")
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
