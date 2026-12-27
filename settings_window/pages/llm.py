from settings_window.constants import *
from settings_window.motion import stagger_in
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, page_layout, setting_hint
from settings_window.widgets import *
from settings_window.workers import *
from bandori_core.process_utils import clamp_int
from bandori_llm.token_usage import (
    HISTORY_MESSAGE_LIMIT_SLIDER_MAX,
    history_message_limit_from_slider,
    history_message_limit_to_slider,
    normalize_history_message_limit,
)


LLM_API_PROFILE_KEYS = (
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "llm_aux_api_url",
    "llm_aux_api_key",
    "llm_aux_model_id",
    "llm_aux_enable_thinking",
    "llm_aux_vision_fallback_enabled",
    "llm_live2d_outfit_recognition_enabled",
    "llm_api_mode",
    "llm_web_search_enabled",
    "llm_web_search_engine",
    "llm_web_search_show_sources",
    "llm_web_fetch_enabled",
    "llm_auto_continue_enabled",
    "llm_auto_continue_max_turns",
    "llm_chat_history_message_limit",
    "llm_compact_history_message_limit",
    "llm_cross_chat_history_enabled",
    "llm_enable_thinking",
    "llm_show_reasoning",
)


class LLMPageMixin:

    @staticmethod
    def _auto_continue_max_turns(value) -> int:
        return clamp_int(value or 5, 1, 20, 5)

    @staticmethod
    def _history_message_limit(value, default: int) -> int:
        return normalize_history_message_limit(value, default)

    @staticmethod
    def _history_message_limit_slider_value(value, default: int) -> int:
        return history_message_limit_to_slider(value, default)

    @staticmethod
    def _history_message_limit_config_value(value) -> int:
        return history_message_limit_from_slider(value)

    @staticmethod
    def _history_message_limit_label(value: int) -> str:
        if int(value) >= HISTORY_MESSAGE_LIMIT_SLIDER_MAX:
            return _tr("SettingsWindow.llm_history_message_limit_unlimited", default="不限")
        return str(value)

    def _build_llm_page(self):
        page = self._make_theme_widget(QWidget())
        layout = page_layout(
            page, _tr("SettingsWindow.llm_title"), _tr("SettingsWindow.llm_subtitle"),
            accent="#8b5cf6", name="LlmPage",
        )
        self._build_llm_profiles(layout)
        self._build_llm_connection(layout)
        self._build_llm_auxiliary(layout)
        self._build_llm_conversation(layout)
        self._build_llm_web(layout)
        self._build_llm_prompt(layout)
        self._build_llm_commands(layout)

        self._llm_api_url.textChanged.connect(self._on_llm_api_mode_changed)
        self._llm_api_mode.currentIndexChanged.connect(self._on_llm_api_mode_changed)
        self._on_llm_api_mode_changed()
        self._load_llm_config()
        self._connect_llm_api_profile_change_tracking()
        self._style_llm_inputs()
        self._connect_theme_changed(self._style_llm_inputs)
        return page

    @staticmethod
    def _llm_edit(parent, placeholder, *, secret=False):
        edit = FluentContextLineEdit(parent)
        edit.setPlaceholderText(placeholder)
        edit.setFixedHeight(36)
        if secret:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        return edit

    def _build_llm_profiles(self, layout):
        group = self._llm_profile_group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_api_profile"), FluentIcon.FOLDER,
            collapsible=True, summary=_tr("SettingsWindow.llm_api_profile_current_none"),
        )
        self._llm_api_profile_combo = SettingsComboBox(group.body)
        self._llm_api_profile_combo.setFixedHeight(36)
        self._llm_api_profile_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._llm_api_profile_combo.currentIndexChanged.connect(self._on_llm_api_profile_selected)
        delete = PushButton(FluentIcon.DELETE, _tr("SettingsWindow.llm_api_profile_delete"), group.body)
        delete.setFixedHeight(36)
        delete.setEnabled(False)
        delete.clicked.connect(self._confirm_llm_api_profile_delete)
        group.add_field(
            _tr("SettingsWindow.llm_profile_select"), self._llm_api_profile_combo, action=delete,
        )

        name = _tr("SettingsWindow.llm_api_profile_name_placeholder")
        self._llm_api_profile_name = self._llm_edit(group.body, name)

        def update_delete():
            combo = self._llm_api_profile_combo
            delete.setEnabled(combo.currentIndex() > 0 or combo.findText(self._llm_api_profile_name.text().strip()) > 0)

        self._llm_api_profile_combo.currentIndexChanged.connect(update_delete)
        self._llm_api_profile_name.textChanged.connect(update_delete)
        save = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.llm_api_profile_save"), group.body)
        save.setFixedHeight(36)
        save.clicked.connect(self._save_llm_api_profile)
        group.add_field(
            name, self._llm_api_profile_name, _tr("SettingsWindow.llm_api_profile_save_hint"), action=save,
        )

    def _build_llm_connection(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.llm_primary_section"), FluentIcon.ROBOT)
        self._llm_api_mode = SettingsComboBox(group.body)
        self._llm_api_mode.addItem(_tr("SettingsWindow.llm_api_mode_chat"), userData="chat_completions")
        self._llm_api_mode.addItem(_tr("SettingsWindow.llm_api_mode_responses"), userData="responses")
        self._llm_api_mode.setFixedHeight(36)
        group.add_row(_tr("SettingsWindow.llm_api_mode"), self._llm_api_mode)

        self._llm_api_url = self._llm_edit(group.body, _tr("SettingsWindow.llm_api_url_placeholder"))
        self._llm_api_url_hint = group.add_field(
            _tr("SettingsWindow.llm_api_url"), self._llm_api_url, _tr("SettingsWindow.llm_api_url_hint_chat_tools"),
        )
        self._llm_api_key = self._llm_edit(group.body, _tr("SettingsWindow.llm_api_key_placeholder"), secret=True)
        group.add_field(_tr("SettingsWindow.llm_api_key"), self._llm_api_key)
        self._llm_model_id = self._llm_edit(group.body, _tr("SettingsWindow.llm_model_id_placeholder"))
        (
            self._llm_primary_model_combo_label,
            self._llm_primary_model_scroll,
            self._llm_primary_model_list,
            self._llm_primary_model_list_layout,
        ) = self._create_llm_model_picker(group, _tr("SettingsWindow.llm_primary_model_id"), self._llm_model_id)

        test = PushButton(FluentIcon.WIFI, _tr("SettingsWindow.llm_test_primary"), group.body)
        test.setFixedHeight(36)
        test.clicked.connect(self._test_connection)
        apply = PrimaryPushButton(FluentIcon.ACCEPT, _tr("SettingsWindow.llm_apply_current"), group.body)
        apply.setFixedHeight(36)
        apply.clicked.connect(self._save_llm_config)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addWidget(test)
        actions.addWidget(apply, 1)
        group.body_layout.addLayout(actions)

    @staticmethod
    def _llm_thinking_combo(parent):
        combo = SettingsComboBox(parent)
        combo.addItems([
            _tr("SettingsWindow.llm_enable_thinking_default"),
            _tr("SettingsWindow.llm_enable_thinking_on"),
            _tr("SettingsWindow.llm_enable_thinking_off"),
        ])
        combo.setFixedHeight(36)
        return combo

    def _build_llm_auxiliary(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_aux_section"), FluentIcon.PHOTO,
            collapsible=True, summary=_tr("SettingsWindow.llm_aux_summary"),
        )
        self._llm_aux_api_url = self._llm_edit(group.body, _tr("SettingsWindow.llm_aux_api_url_placeholder"))
        group.add_field(_tr("SettingsWindow.llm_aux_api_url"), self._llm_aux_api_url)
        self._llm_aux_api_key = self._llm_edit(group.body, _tr("SettingsWindow.llm_aux_api_key_placeholder"), secret=True)
        group.add_field(_tr("SettingsWindow.llm_aux_api_key"), self._llm_aux_api_key)
        self._llm_aux_model_id = self._llm_edit(group.body, _tr("SettingsWindow.llm_aux_model_id_placeholder"))
        (
            self._llm_aux_model_combo_label,
            self._llm_aux_model_scroll,
            self._llm_aux_model_list,
            self._llm_aux_model_list_layout,
        ) = self._create_llm_model_picker(group, _tr("SettingsWindow.llm_aux_model_id"), self._llm_aux_model_id)
        test = PushButton(FluentIcon.WIFI, _tr("SettingsWindow.llm_aux_test"), group.body)
        test.setFixedHeight(36)
        test.clicked.connect(self._test_aux_connection)
        group.body_layout.addWidget(test)

        self._llm_aux_enable_thinking = self._llm_thinking_combo(group.body)
        group.add_row(_tr("SettingsWindow.llm_aux_enable_thinking"), self._llm_aux_enable_thinking)
        self._llm_aux_vision_fallback_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.llm_aux_vision_fallback_enabled"), self._llm_aux_vision_fallback_enabled)
        self._llm_live2d_outfit_recognition_enabled = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.llm_live2d_outfit_recognition_enabled"), self._llm_live2d_outfit_recognition_enabled,
            _tr("SettingsWindow.llm_live2d_outfit_recognition_hint"),
        )

    def _build_llm_conversation(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_conversation_section"), FluentIcon.CHAT, collapsible=True,
        )
        self._llm_enable_thinking = self._llm_thinking_combo(group.body)
        group.add_row(_tr("SettingsWindow.llm_enable_thinking"), self._llm_enable_thinking)
        self._llm_show_reasoning = SwitchButton(group.body)
        self._llm_show_reasoning.setChecked(True)
        group.add_row(_tr("SettingsWindow.llm_show_reasoning"), self._llm_show_reasoning)

        self._llm_auto_continue_enabled = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.llm_auto_continue_enabled"), self._llm_auto_continue_enabled,
            _tr("SettingsWindow.llm_auto_continue_hint"),
        )
        self._llm_auto_continue_max_turns = SpinBox(group.body)
        self._llm_auto_continue_max_turns.setRange(1, 20)
        self._llm_auto_continue_max_turns.setValue(5)
        self._llm_auto_continue_max_turns.setFixedHeight(36)
        group.add_row(_tr("SettingsWindow.llm_auto_continue_max_turns"), self._llm_auto_continue_max_turns)

        def history_slider(title, initial):
            slider = Slider(Qt.Orientation.Horizontal, group.body)
            slider.setRange(2, HISTORY_MESSAGE_LIMIT_SLIDER_MAX)
            slider.setSingleStep(1)
            slider.setValue(initial)
            value = BodyLabel(str(initial), group.body)
            slider.valueChanged.connect(lambda count: value.setText(self._history_message_limit_label(count)))
            group.add_slider(title, slider, value)
            return slider, value

        self._llm_chat_history_message_limit, self._llm_chat_history_message_limit_value = history_slider(
            _tr("SettingsWindow.llm_chat_history_message_limit"), 40,
        )
        self._llm_compact_history_message_limit, self._llm_compact_history_message_limit_value = history_slider(
            _tr("SettingsWindow.llm_compact_history_message_limit"), 12,
        )
        group.body_layout.addWidget(setting_hint(_tr("SettingsWindow.llm_history_message_limit_hint"), group.body))
        self._llm_cross_chat_history_enabled = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.llm_cross_chat_history_enabled"), self._llm_cross_chat_history_enabled,
            _tr("SettingsWindow.llm_cross_chat_history_enabled_hint"),
        )

        def refresh_summary():
            group.setSummary(_tr(
                "SettingsWindow.llm_conversation_summary",
                thinking=self._llm_enable_thinking.currentText(),
                chat=self._llm_chat_history_message_limit_value.text(),
                compact=self._llm_compact_history_message_limit_value.text(),
            ))

        self._llm_enable_thinking.currentIndexChanged.connect(refresh_summary)
        self._llm_chat_history_message_limit.valueChanged.connect(refresh_summary)
        self._llm_compact_history_message_limit.valueChanged.connect(refresh_summary)
        refresh_summary()

    def _build_llm_web(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_web_section"), FluentIcon.GLOBE, collapsible=True,
        )
        self._llm_web_search_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.llm_web_search_enabled"), self._llm_web_search_enabled)
        self._llm_web_search_engine = SettingsComboBox(group.body)
        for engine in ("bing", "bing_cn", "google", "duckduckgo", "baidu"):
            self._llm_web_search_engine.addItem(_tr("SettingsWindow.search_engine_" + engine), userData=engine)
        self._llm_web_search_engine.setFixedHeight(36)
        group.add_row(_tr("SettingsWindow.llm_web_search_engine"), self._llm_web_search_engine)
        self._llm_web_search_show_sources = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.llm_web_search_show_sources"), self._llm_web_search_show_sources)
        self._llm_web_search_enabled.checkedChanged.connect(self._on_llm_web_search_enabled_changed)
        self._on_llm_web_search_enabled_changed(self._llm_web_search_enabled.isChecked())
        self._llm_web_fetch_enabled = SwitchButton(group.body)
        group.add_row(
            _tr("SettingsWindow.llm_web_fetch_enabled"), self._llm_web_fetch_enabled,
            _tr("SettingsWindow.llm_web_fetch_hint"),
        )
        group.body_layout.addWidget(setting_hint(_tr("SettingsWindow.llm_capability_hint"), group.body))

        def refresh_summary():
            off = _tr("ChatCommand.state_off")
            group.setSummary(_tr(
                "SettingsWindow.llm_web_summary",
                engine=self._llm_web_search_engine.currentText() if self._llm_web_search_enabled.isChecked() else off,
                access=_tr("ChatCommand.state_on") if self._llm_web_fetch_enabled.isChecked() else off,
            ))

        self._llm_web_search_enabled.checkedChanged.connect(refresh_summary)
        self._llm_web_search_engine.currentIndexChanged.connect(refresh_summary)
        self._llm_web_fetch_enabled.checkedChanged.connect(refresh_summary)
        refresh_summary()

    def _build_llm_prompt(self, layout):
        title = _tr("SettingsWindow.llm_custom_system_prompt")
        group = SettingsGroup(
            layout, title, FluentIcon.EDIT, collapsible=True, summary=_tr("SettingsWindow.llm_custom_system_prompt_hint"),
        )
        self._llm_custom_system_prompt_enabled = SwitchButton(group.body)
        group.add_row(_tr("SettingsWindow.llm_custom_system_prompt_enabled"), self._llm_custom_system_prompt_enabled)
        self._llm_custom_system_prompt = FluentContextTextEdit(group.body)
        self._llm_custom_system_prompt.setAccessibleName(title)
        self._llm_custom_system_prompt.setPlaceholderText(_tr("SettingsWindow.llm_custom_system_prompt_placeholder"))
        self._llm_custom_system_prompt.setFixedHeight(128)
        self._llm_custom_system_prompt_enabled.checkedChanged.connect(self._on_llm_custom_system_prompt_enabled_changed)
        self._on_llm_custom_system_prompt_enabled_changed(self._llm_custom_system_prompt_enabled.isChecked())
        group.body_layout.addWidget(self._llm_custom_system_prompt)

    @staticmethod
    def _build_llm_commands(layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_chat_commands_title"), FluentIcon.COMMAND_PROMPT,
            collapsible=True, summary="@stop   ·   @tokens   ·   @cot   ·   @websearch   ·   @sys-instruction",
        )
        for text in (
            _tr("SettingsWindow.llm_chat_commands_hint"),
            _tr("SettingsWindow.llm_chat_commands_cot"),
            _tr("SettingsWindow.llm_chat_commands_websearch"),
            _tr("SettingsWindow.llm_chat_commands_sys_instruction"),
        ):
            command = BodyLabel(text, group.body)
            command.setWordWrap(True)
            command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            group.body_layout.addWidget(command)

    def _create_llm_model_picker(self, group, title, edit):
        parent = group.body
        fetch = PushButton(FluentIcon.SYNC, _tr("SettingsWindow.llm_fetch"), parent)
        fetch.setFixedHeight(36)
        fetch.clicked.connect(lambda: self._fetch_models(edit))
        group.add_field(title, edit, action=fetch)

        label = setting_hint(_tr("SettingsWindow.llm_available_models"), parent)
        group.body_layout.addWidget(label)
        label.hide()

        scroll = ScrollArea(parent)
        group.body_layout.addWidget(scroll)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(64)
        scroll.setMaximumHeight(160)
        scroll.hide()

        list_widget = QWidget(parent)
        list_widget.setObjectName("modelChoices")
        list_layout = QVBoxLayout(list_widget)
        list_layout.setContentsMargins(0, 2, 0, 2)
        list_layout.setSpacing(1)
        scroll.setWidget(list_widget)
        return label, scroll, list_widget, list_layout

    def _connect_llm_api_profile_change_tracking(self):
        for widget in (
            self._llm_api_url,
            self._llm_api_key,
            self._llm_model_id,
            self._llm_aux_api_url,
            self._llm_aux_api_key,
            self._llm_aux_model_id,
        ):
            widget.textChanged.connect(self._on_llm_api_profile_field_changed)
        for widget in (
            self._llm_enable_thinking,
            self._llm_aux_enable_thinking,
            self._llm_api_mode,
            self._llm_web_search_engine,
        ):
            widget.currentIndexChanged.connect(self._on_llm_api_profile_field_changed)
        for widget in (
            self._llm_show_reasoning,
            self._llm_aux_vision_fallback_enabled,
            self._llm_live2d_outfit_recognition_enabled,
            self._llm_web_search_enabled,
            self._llm_web_search_show_sources,
            self._llm_web_fetch_enabled,
            self._llm_auto_continue_enabled,
            self._llm_cross_chat_history_enabled,
        ):
            widget.checkedChanged.connect(self._on_llm_api_profile_field_changed)
        for widget in (
            self._llm_auto_continue_max_turns,
            self._llm_chat_history_message_limit,
            self._llm_compact_history_message_limit,
        ):
            widget.valueChanged.connect(self._on_llm_api_profile_field_changed)

    def _on_llm_api_profile_field_changed(self, *_args):
        if getattr(self, "_loading_llm_profile", False):
            return
        if self._cfg and self._llm_api_profile_widgets_ready():
            self._update_current_llm_api_profile_label()

    def _llm_api_profile_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_llm_profile_group",
                "_llm_api_url",
                "_llm_api_key",
                "_llm_model_id",
                "_llm_aux_api_url",
                "_llm_aux_api_key",
                "_llm_aux_model_id",
                "_llm_aux_enable_thinking",
                "_llm_aux_vision_fallback_enabled",
                "_llm_live2d_outfit_recognition_enabled",
                "_llm_api_mode",
                "_llm_web_search_enabled",
                "_llm_web_search_engine",
                "_llm_web_search_show_sources",
                "_llm_web_fetch_enabled",
                "_llm_auto_continue_enabled",
                "_llm_auto_continue_max_turns",
                "_llm_chat_history_message_limit",
                "_llm_compact_history_message_limit",
                "_llm_cross_chat_history_enabled",
                "_llm_enable_thinking",
                "_llm_show_reasoning",
            )
        )

    def _llm_config_widgets_ready(self) -> bool:
        return all(
            hasattr(self, attr)
            for attr in (
                "_llm_api_url",
                "_llm_api_url_hint",
                "_llm_api_key",
                "_llm_model_id",
                "_llm_aux_api_url",
                "_llm_aux_api_key",
                "_llm_aux_model_id",
                "_llm_aux_enable_thinking",
                "_llm_aux_vision_fallback_enabled",
                "_llm_live2d_outfit_recognition_enabled",
                "_llm_api_profile_combo",
                "_llm_api_profile_name",
                "_llm_api_mode",
                "_llm_web_search_enabled",
                "_llm_web_search_engine",
                "_llm_web_search_show_sources",
                "_llm_web_fetch_enabled",
                "_llm_auto_continue_enabled",
                "_llm_auto_continue_max_turns",
                "_llm_chat_history_message_limit",
                "_llm_compact_history_message_limit",
                "_llm_cross_chat_history_enabled",
                "_llm_custom_system_prompt_enabled",
                "_llm_custom_system_prompt",
                "_llm_enable_thinking",
                "_llm_show_reasoning",
                "_user_profile_combo",
                "_save_user_profile_btn",
                "_delete_user_profile_btn",
                "_user_name",
                "_pov_mode",
                "_pov_custom_prompt",
                "_pov_persona_combo",
                "_pov_role_character",
                "_user_avatar_preview",
                "_user_avatar_reset_btn",
                "_avatar_color_btns",
            )
        )

    def _style_llm_inputs(self):
        if not self._llm_config_widgets_ready():
            return
        dark = isDarkTheme()
        input_bg = "#282828" if dark else "#ffffff"
        input_border = "#505050" if dark else "#d0d0d0"
        text_color = "#e8e8e8" if dark else "#000000"
        style = f"""
            QLineEdit {{
                background: {input_bg};
                color: {text_color};
                border: 1px solid {input_border};
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 13px;
            }}
            QLineEdit:focus {{
                border-color: {BANDORI_PRIMARY_DARK if dark else BANDORI_PRIMARY};
            }}
            QTextEdit {{
                background: {input_bg};
                color: {text_color};
                border: 1px solid {input_border};
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 13px;
            }}
            QTextEdit:focus {{
                border-color: {BANDORI_PRIMARY_DARK if dark else BANDORI_PRIMARY};
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """
        self._llm_api_url.setStyleSheet(style)
        self._llm_api_key.setStyleSheet(style)
        self._llm_model_id.setStyleSheet(style)
        self._llm_aux_api_url.setStyleSheet(style)
        self._llm_aux_api_key.setStyleSheet(style)
        self._llm_aux_model_id.setStyleSheet(style)
        self._llm_api_profile_name.setStyleSheet(style)
        self._llm_custom_system_prompt.setStyleSheet(style)
        for choices in (self._llm_primary_model_list, self._llm_aux_model_list):
            choices.setStyleSheet(f"""
                QWidget#modelChoices {{ background: {input_bg}; }}
                QPushButton {{
                    text-align: left;
                    padding: 6px 14px;
                    border: none;
                    border-radius: 6px;
                    background: transparent;
                    font-size: 13px;
                    color: {text_color};
                }}
                QPushButton:hover, QPushButton:focus {{
                    background: {BANDORI_PRIMARY_SOFT_DARK_HOVER if dark else BANDORI_PRIMARY_SOFT_HOVER};
                }}
            """)
        self._user_name.setStyleSheet(style)
        self._pov_custom_prompt.setStyleSheet(style)
        self._style_avatar_buttons()
        self._update_user_avatar_preview()

    def _load_llm_config(self):
        if self._cfg and self._llm_config_widgets_ready():
            self._llm_api_url.setText(self._cfg.get("llm_api_url", ""))
            self._llm_api_key.setText(self._cfg.get("llm_api_key", ""))
            self._llm_model_id.setText(self._cfg.get("llm_model_id", ""))
            self._llm_aux_api_url.setText(self._cfg.get("llm_aux_api_url", ""))
            self._llm_aux_api_key.setText(self._cfg.get("llm_aux_api_key", ""))
            self._llm_aux_model_id.setText(self._cfg.get("llm_aux_model_id", ""))
            aux_thinking_val = self._cfg.get("llm_aux_enable_thinking", None)
            if aux_thinking_val is True:
                self._llm_aux_enable_thinking.setCurrentIndex(1)
            elif aux_thinking_val is False:
                self._llm_aux_enable_thinking.setCurrentIndex(2)
            else:
                self._llm_aux_enable_thinking.setCurrentIndex(0)
            self._llm_aux_vision_fallback_enabled.setChecked(bool(self._cfg.get("llm_aux_vision_fallback_enabled", False)))
            self._llm_live2d_outfit_recognition_enabled.setChecked(bool(self._cfg.get("llm_live2d_outfit_recognition_enabled", False)))
            api_mode = self._cfg.get("llm_api_mode", "chat_completions")
            for i in range(self._llm_api_mode.count()):
                if self._llm_api_mode.itemData(i) == api_mode:
                    self._llm_api_mode.setCurrentIndex(i)
                    break
            self._llm_web_search_enabled.setChecked(bool(self._cfg.get("llm_web_search_enabled", False)))
            web_search_engine = self._cfg.get("llm_web_search_engine", "bing_cn")
            for i in range(self._llm_web_search_engine.count()):
                if self._llm_web_search_engine.itemData(i) == web_search_engine:
                    self._llm_web_search_engine.setCurrentIndex(i)
                    break
            self._llm_web_search_show_sources.setChecked(bool(self._cfg.get("llm_web_search_show_sources", True)))
            self._llm_web_fetch_enabled.setChecked(bool(self._cfg.get("llm_web_fetch_enabled", False)))
            self._llm_auto_continue_enabled.setChecked(bool(self._cfg.get("llm_auto_continue_enabled", False)))
            self._llm_auto_continue_max_turns.setValue(
                self._auto_continue_max_turns(
                    self._cfg.get("llm_auto_continue_max_turns", 5)
                )
            )
            self._llm_chat_history_message_limit.setValue(
                self._history_message_limit_slider_value(
                    self._cfg.get("llm_chat_history_message_limit", 40),
                    40,
                )
            )
            self._llm_compact_history_message_limit.setValue(
                self._history_message_limit_slider_value(
                    self._cfg.get("llm_compact_history_message_limit", 12),
                    12,
                )
            )
            self._llm_cross_chat_history_enabled.setChecked(bool(self._cfg.get("llm_cross_chat_history_enabled", True)))
            self._llm_custom_system_prompt_enabled.setChecked(bool(self._cfg.get("llm_custom_system_prompt_enabled", True)))
            self._llm_custom_system_prompt.setPlainText(self._cfg.get("llm_custom_system_prompt", ""))
            self._on_llm_custom_system_prompt_enabled_changed(
                self._llm_custom_system_prompt_enabled.isChecked()
            )
            self._on_llm_web_search_enabled_changed(self._llm_web_search_enabled.isChecked())
            self._on_llm_api_mode_changed(self._llm_api_mode.currentIndex())
            profile = self._cfg.active_user_profile() if hasattr(self._cfg, "active_user_profile") else {}
            self._reload_user_profile_combo(profile.get("key", self._cfg.get("active_user_profile", "")))
            if profile:
                self._load_user_profile_fields(profile)
            else:
                self._saved_user_name = self._cfg.get("user_name", "")
                self._user_name.setText(self._saved_user_name)
                self._user_avatar_path_pending = str(self._cfg.get("user_avatar_path", "") or "").strip()
                saved_color = self._cfg.get("user_avatar_color", BANDORI_PRIMARY)
                for btn in self._avatar_color_btns:
                    btn.setChecked(btn.property("avatar_color") == saved_color)
                self._update_user_avatar_preview()
            thinking_val = self._cfg.get("llm_enable_thinking", None)
            if thinking_val is True:
                self._llm_enable_thinking.setCurrentIndex(1)
            elif thinking_val is False:
                self._llm_enable_thinking.setCurrentIndex(2)
            else:
                self._llm_enable_thinking.setCurrentIndex(0)
            self._llm_show_reasoning.setChecked(bool(self._cfg.get("llm_show_reasoning", True)))
            mode = self._cfg.get("pov_mode", "off")
            for i in range(self._pov_mode.count()):
                if self._pov_mode.itemData(i) == mode:
                    self._pov_mode.setCurrentIndex(i)
                    break
            self._pov_custom_prompt.setPlainText(self._cfg.get("pov_custom_prompt", ""))
            self._reload_pov_persona_combo()
            saved_role = self._cfg.get("pov_role_character", "")
            for i in range(self._pov_role_character.count()):
                if self._pov_role_character.itemData(i) == saved_role:
                    self._pov_role_character.setCurrentIndex(i)
                    break
            self._on_pov_mode_changed(self._pov_mode.currentIndex())
            self._reload_llm_api_profiles(
                self._cfg.get("llm_active_api_profile", "") or self._matching_llm_api_profile_name()
            )
            self._update_current_llm_api_profile_label()

    def _normalized_llm_api_profiles(self) -> list[dict]:
        if not self._cfg:
            return []
        profiles = self._cfg.get("llm_api_profiles", [])
        if not isinstance(profiles, list):
            return []
        normalized = []
        seen = set()
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            name = str(profile.get("name", "") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            api_mode = str(profile.get("llm_api_mode", "chat_completions") or "chat_completions")
            if api_mode not in ("chat_completions", "responses"):
                api_mode = "chat_completions"
            normalized.append({
                "name": name,
                "llm_api_url": str(profile.get("llm_api_url", "") or "").strip(),
                "llm_api_key": str(profile.get("llm_api_key", "") or "").strip(),
                "llm_model_id": str(profile.get("llm_model_id", "") or "").strip(),
                "llm_aux_api_url": str(profile.get("llm_aux_api_url", "") or "").strip(),
                "llm_aux_api_key": str(profile.get("llm_aux_api_key", "") or "").strip(),
                "llm_aux_model_id": str(profile.get("llm_aux_model_id", "") or "").strip(),
                "llm_aux_enable_thinking": profile.get("llm_aux_enable_thinking", None)
                if profile.get("llm_aux_enable_thinking", None) in (True, False, None) else None,
                "llm_aux_vision_fallback_enabled": bool(profile.get("llm_aux_vision_fallback_enabled", False)),
                "llm_live2d_outfit_recognition_enabled": bool(profile.get("llm_live2d_outfit_recognition_enabled", False)),
                "llm_api_mode": api_mode,
                "llm_web_search_enabled": bool(profile.get("llm_web_search_enabled", False)),
                "llm_web_search_engine": str(profile.get("llm_web_search_engine", "bing_cn") or "bing_cn"),
                "llm_web_search_show_sources": bool(profile.get("llm_web_search_show_sources", True)),
                "llm_web_fetch_enabled": bool(profile.get("llm_web_fetch_enabled", False)),
                "llm_auto_continue_enabled": bool(profile.get("llm_auto_continue_enabled", False)),
                "llm_auto_continue_max_turns": self._auto_continue_max_turns(
                    profile.get("llm_auto_continue_max_turns", 5)
                ),
                "llm_chat_history_message_limit": self._history_message_limit(
                    profile.get("llm_chat_history_message_limit", 40),
                    40,
                ),
                "llm_compact_history_message_limit": self._history_message_limit(
                    profile.get("llm_compact_history_message_limit", 12),
                    12,
                ),
                "llm_cross_chat_history_enabled": bool(profile.get("llm_cross_chat_history_enabled", True)),
                "llm_enable_thinking": profile.get("llm_enable_thinking", None)
                if profile.get("llm_enable_thinking", None) in (True, False, None) else None,
                "llm_show_reasoning": bool(profile.get("llm_show_reasoning", True)),
            })
        return normalized

    def _current_llm_api_profile(self, name: str) -> dict:
        thinking_idx = self._llm_enable_thinking.currentIndex()
        thinking = True if thinking_idx == 1 else False if thinking_idx == 2 else None
        aux_thinking_idx = self._llm_aux_enable_thinking.currentIndex()
        aux_thinking = True if aux_thinking_idx == 1 else False if aux_thinking_idx == 2 else None
        return {
            "name": name.strip(),
            "llm_api_url": self._llm_api_url.text().strip(),
            "llm_api_key": self._llm_api_key.text().strip(),
            "llm_model_id": self._llm_model_id.text().strip(),
            "llm_aux_api_url": self._llm_aux_api_url.text().strip(),
            "llm_aux_api_key": self._llm_aux_api_key.text().strip(),
            "llm_aux_model_id": self._llm_aux_model_id.text().strip(),
            "llm_aux_enable_thinking": aux_thinking,
            "llm_aux_vision_fallback_enabled": self._llm_aux_vision_fallback_enabled.isChecked(),
            "llm_live2d_outfit_recognition_enabled": self._llm_live2d_outfit_recognition_enabled.isChecked(),
            "llm_api_mode": self._llm_api_mode.itemData(self._llm_api_mode.currentIndex()) or "chat_completions",
            "llm_web_search_enabled": self._llm_web_search_enabled.isChecked(),
            "llm_web_search_engine": self._llm_web_search_engine.itemData(self._llm_web_search_engine.currentIndex()) or "bing_cn",
            "llm_web_search_show_sources": self._llm_web_search_show_sources.isChecked(),
            "llm_web_fetch_enabled": self._llm_web_fetch_enabled.isChecked(),
            "llm_auto_continue_enabled": self._llm_auto_continue_enabled.isChecked(),
            "llm_auto_continue_max_turns": self._llm_auto_continue_max_turns.value(),
            "llm_chat_history_message_limit": self._history_message_limit_config_value(
                self._llm_chat_history_message_limit.value()
            ),
            "llm_compact_history_message_limit": self._history_message_limit_config_value(
                self._llm_compact_history_message_limit.value()
            ),
            "llm_cross_chat_history_enabled": self._llm_cross_chat_history_enabled.isChecked(),
            "llm_enable_thinking": thinking,
            "llm_show_reasoning": self._llm_show_reasoning.isChecked(),
        }

    def _saved_llm_api_profile(self, name: str = "__current__") -> dict:
        if not self._cfg:
            return {"name": name}
        return {
            "name": name.strip(),
            "llm_api_url": str(self._cfg.get("llm_api_url", "") or "").strip(),
            "llm_api_key": str(self._cfg.get("llm_api_key", "") or "").strip(),
            "llm_model_id": str(self._cfg.get("llm_model_id", "") or "").strip(),
            "llm_aux_api_url": str(self._cfg.get("llm_aux_api_url", "") or "").strip(),
            "llm_aux_api_key": str(self._cfg.get("llm_aux_api_key", "") or "").strip(),
            "llm_aux_model_id": str(self._cfg.get("llm_aux_model_id", "") or "").strip(),
            "llm_aux_enable_thinking": self._cfg.get("llm_aux_enable_thinking", None)
            if self._cfg.get("llm_aux_enable_thinking", None) in (True, False, None) else None,
            "llm_aux_vision_fallback_enabled": bool(self._cfg.get("llm_aux_vision_fallback_enabled", False)),
            "llm_live2d_outfit_recognition_enabled": bool(self._cfg.get("llm_live2d_outfit_recognition_enabled", False)),
            "llm_api_mode": self._cfg.get("llm_api_mode", "chat_completions") or "chat_completions",
            "llm_web_search_enabled": bool(self._cfg.get("llm_web_search_enabled", False)),
            "llm_web_search_engine": self._cfg.get("llm_web_search_engine", "bing_cn") or "bing_cn",
            "llm_web_search_show_sources": bool(self._cfg.get("llm_web_search_show_sources", True)),
            "llm_web_fetch_enabled": bool(self._cfg.get("llm_web_fetch_enabled", False)),
            "llm_auto_continue_enabled": bool(self._cfg.get("llm_auto_continue_enabled", False)),
            "llm_auto_continue_max_turns": self._auto_continue_max_turns(
                self._cfg.get("llm_auto_continue_max_turns", 5)
            ),
            "llm_chat_history_message_limit": self._history_message_limit(
                self._cfg.get("llm_chat_history_message_limit", 40),
                40,
            ),
            "llm_compact_history_message_limit": self._history_message_limit(
                self._cfg.get("llm_compact_history_message_limit", 12),
                12,
            ),
            "llm_cross_chat_history_enabled": bool(self._cfg.get("llm_cross_chat_history_enabled", True)),
            "llm_enable_thinking": self._cfg.get("llm_enable_thinking", None)
            if self._cfg.get("llm_enable_thinking", None) in (True, False, None) else None,
            "llm_show_reasoning": bool(self._cfg.get("llm_show_reasoning", True)),
        }

    def _llm_profiles_equal(self, left: dict, right: dict) -> bool:
        return all(left.get(key) == right.get(key) for key in LLM_API_PROFILE_KEYS)

    def _llm_profile_api_identity_equal(self, left: dict, right: dict) -> bool:
        keys = (
            "llm_api_url",
            "llm_api_key",
            "llm_model_id",
            "llm_aux_api_url",
            "llm_aux_api_key",
            "llm_aux_model_id",
            "llm_aux_enable_thinking",
            "llm_aux_vision_fallback_enabled",
            "llm_api_mode",
        )
        return all(left.get(key) == right.get(key) for key in keys)

    def _matching_llm_api_profile_name(self) -> str:
        current = self._current_llm_api_profile("__current__")
        profiles = self._normalized_llm_api_profiles()
        for profile in profiles:
            if self._llm_profiles_equal(current, profile):
                return profile["name"]

        preferred_names = []
        combo_index = self._llm_api_profile_combo.currentIndex()
        combo_name = ""
        if combo_index >= 0:
            combo_name = self._llm_api_profile_combo.itemData(combo_index) or ""
        if combo_name:
            preferred_names.append(combo_name)
        if self._cfg:
            active_name = str(self._cfg.get("llm_active_api_profile", "") or "").strip()
            if active_name and active_name not in preferred_names:
                preferred_names.append(active_name)

        for name in preferred_names:
            for profile in profiles:
                if profile["name"] == name and self._llm_profile_api_identity_equal(current, profile):
                    return profile["name"]

        for profile in profiles:
            if self._llm_profile_api_identity_equal(current, profile):
                return profile["name"]
        return ""

    def _applied_llm_api_profile_display_name(self) -> tuple[str, bool]:
        if not self._cfg:
            return "", False
        current = (
            self._current_llm_api_profile("__current__")
            if self._llm_api_profile_widgets_ready()
            else self._saved_llm_api_profile("__current__")
        )
        profiles = self._normalized_llm_api_profiles()
        active_name = str(self._cfg.get("llm_active_api_profile", "") or "").strip()
        active_profile = next(
            (profile for profile in profiles if profile["name"] == active_name),
            None,
        )
        if not (
            current.get("llm_api_url")
            or current.get("llm_api_key")
            or current.get("llm_model_id")
        ):
            if active_profile:
                return active_profile["name"], True
            return "", False
        for profile in profiles:
            if self._llm_profiles_equal(current, profile):
                return profile["name"], False

        if active_profile:
            return active_profile["name"], True
        for profile in profiles:
            if self._llm_profile_api_identity_equal(current, profile):
                return profile["name"], True
        return "", True

    def _update_current_llm_api_profile_label(self):
        name, modified = self._applied_llm_api_profile_display_name()
        if name:
            key = (
                "SettingsWindow.llm_api_profile_current_modified"
                if modified else
                "SettingsWindow.llm_api_profile_current"
            )
            # A long, unbroken profile name must not widen the entire settings pane.
            summary = self._llm_profile_group.summary
            display_name = summary.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 220)
            self._llm_profile_group.setSummary(_tr(key, name=display_name))
            self._llm_profile_group.toggle.setAccessibleDescription(_tr(key, name=name))
        elif modified:
            self._llm_profile_group.setSummary(_tr("SettingsWindow.llm_api_profile_current_custom"))
        else:
            self._llm_profile_group.setSummary(_tr("SettingsWindow.llm_api_profile_current_none"))

    def _reload_llm_api_profiles(self, selected_name: str = ""):
        self._loading_llm_profile = True
        try:
            profiles = self._normalized_llm_api_profiles()
            current_name = selected_name or self._llm_api_profile_name.text().strip()
            self._llm_api_profile_combo.clear()
            self._llm_api_profile_combo.addItem(_tr("SettingsWindow.llm_api_profile_none", default="未选择"), userData="")
            selected_index = 0
            for profile in profiles:
                self._llm_api_profile_combo.addItem(profile["name"], userData=profile["name"])
                if profile["name"] == current_name:
                    selected_index = self._llm_api_profile_combo.count() - 1
            self._llm_api_profile_combo.setCurrentIndex(selected_index)
            if selected_index > 0:
                self._llm_api_profile_name.setText(current_name)
            elif not selected_name:
                self._llm_api_profile_name.clear()
        finally:
            self._loading_llm_profile = False

    def _apply_llm_api_profile(self, profile: dict):
        self._llm_api_url.setText(profile.get("llm_api_url", ""))
        self._llm_api_key.setText(profile.get("llm_api_key", ""))
        self._llm_model_id.setText(profile.get("llm_model_id", ""))
        self._llm_aux_api_url.setText(profile.get("llm_aux_api_url", ""))
        self._llm_aux_api_key.setText(profile.get("llm_aux_api_key", ""))
        self._llm_aux_model_id.setText(profile.get("llm_aux_model_id", ""))
        aux_thinking = profile.get("llm_aux_enable_thinking", None)
        self._llm_aux_enable_thinking.setCurrentIndex(1 if aux_thinking is True else 2 if aux_thinking is False else 0)
        self._llm_aux_vision_fallback_enabled.setChecked(bool(profile.get("llm_aux_vision_fallback_enabled", False)))
        self._llm_live2d_outfit_recognition_enabled.setChecked(bool(profile.get("llm_live2d_outfit_recognition_enabled", False)))
        api_mode = profile.get("llm_api_mode", "chat_completions")
        for i in range(self._llm_api_mode.count()):
            if self._llm_api_mode.itemData(i) == api_mode:
                self._llm_api_mode.setCurrentIndex(i)
                break
        self._llm_web_search_enabled.setChecked(bool(profile.get("llm_web_search_enabled", False)))
        web_search_engine = str(profile.get("llm_web_search_engine", "bing_cn") or "bing_cn")
        for i in range(self._llm_web_search_engine.count()):
            if self._llm_web_search_engine.itemData(i) == web_search_engine:
                self._llm_web_search_engine.setCurrentIndex(i)
                break
        self._llm_web_search_show_sources.setChecked(bool(profile.get("llm_web_search_show_sources", True)))
        self._llm_web_fetch_enabled.setChecked(bool(profile.get("llm_web_fetch_enabled", False)))
        self._llm_auto_continue_enabled.setChecked(bool(profile.get("llm_auto_continue_enabled", False)))
        self._llm_auto_continue_max_turns.setValue(
            self._auto_continue_max_turns(
                profile.get("llm_auto_continue_max_turns", 5)
            )
        )
        self._llm_chat_history_message_limit.setValue(
            self._history_message_limit_slider_value(
                profile.get("llm_chat_history_message_limit", 40),
                40,
            )
        )
        self._llm_compact_history_message_limit.setValue(
            self._history_message_limit_slider_value(
                profile.get("llm_compact_history_message_limit", 12),
                12,
            )
        )
        self._llm_cross_chat_history_enabled.setChecked(bool(profile.get("llm_cross_chat_history_enabled", True)))
        self._on_llm_web_search_enabled_changed(self._llm_web_search_enabled.isChecked())
        thinking = profile.get("llm_enable_thinking", None)
        self._llm_enable_thinking.setCurrentIndex(1 if thinking is True else 2 if thinking is False else 0)
        self._llm_show_reasoning.setChecked(bool(profile.get("llm_show_reasoning", True)))
        self._on_llm_api_mode_changed(self._llm_api_mode.currentIndex())

    def _on_llm_api_profile_selected(self, index: int):
        if self._loading_llm_profile or index < 0:
            return
        name = self._llm_api_profile_combo.itemData(index) or ""
        self._llm_api_profile_name.setText(name)
        if not name:
            return
        for profile in self._normalized_llm_api_profiles():
            if profile["name"] == name:
                self._loading_llm_profile = True
                try:
                    self._apply_llm_api_profile(profile)
                finally:
                    self._loading_llm_profile = False
                self._update_current_llm_api_profile_label()
                return

    def _save_llm_api_profile(self):
        if not self._cfg or not self._llm_config_widgets_ready():
            return False
        name = self._llm_api_profile_name.text().strip()
        if not name:
            current = self._llm_api_profile_combo.itemData(self._llm_api_profile_combo.currentIndex()) or ""
            name = current.strip()
        if not name:
            InfoBar.warning(
                _tr("SettingsWindow.llm_api_profile_name_required_title", default="需要名称"),
                _tr("SettingsWindow.llm_api_profile_name_required_content", default="请先填写配置名称。"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False
        profile = self._current_llm_api_profile(name)
        previous_values = {
            key: self._cfg.get(key)
            for key in ("llm_api_profiles", "llm_active_api_profile", *LLM_API_PROFILE_KEYS)
        }
        profiles = [p for p in self._normalized_llm_api_profiles() if p["name"] != name]
        profiles.append(profile)
        self._cfg.set("llm_api_profiles", profiles)
        for key in LLM_API_PROFILE_KEYS:
            self._cfg.set(key, profile[key])
        self._cfg.set("llm_active_api_profile", name)
        try:
            _require_config_saved(self._cfg)
            self._reload_llm_api_profiles(name)
            self._update_current_llm_api_profile_label()
            if hasattr(self, "settings_changed") and hasattr(self, "_user_profile_settings_data"):
                self.settings_changed.emit(self._user_profile_settings_data())
            InfoBar.success(
                _tr("SettingsWindow.llm_api_profile_saved_title", default="档案已保存"),
                _tr("SettingsWindow.llm_api_profile_saved_content", default="API 档案已保存并应用为当前配置。"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return True
        except Exception as exc:
            for key, value in previous_values.items():
                self._cfg.set(key, value)
            InfoBar.error(
                _tr("SettingsWindow.llm_save_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    def _confirm_llm_api_profile_delete(self):
        name = self._llm_api_profile_combo.currentData() or self._llm_api_profile_name.text().strip()
        if not name:
            return
        dialog = MessageBoxBase(self)
        dialog.viewLayout.addWidget(SubtitleLabel(_tr("SettingsWindow.memory_delete_confirm_title"), dialog))
        question = BodyLabel(dialog)
        question.setTextFormat(Qt.TextFormat.PlainText)
        question.setWordWrap(True)
        question.setText(_tr("SettingsWindow.llm_api_profile_confirm_delete", name=name))
        dialog.viewLayout.addWidget(question)
        dialog.widget.setFixedWidth(440)
        dialog.yesButton.setText(_tr("Common.delete"))
        dialog.cancelButton.setText(_tr("SettingsWindow.custom_model_import_cancel"))
        dialog.cancelButton.setFocus()
        if dialog.exec():
            self._delete_llm_api_profile()
        dialog.deleteLater()

    def _delete_llm_api_profile(self):
        if not self._cfg or not self._llm_config_widgets_ready():
            return False
        name = self._llm_api_profile_combo.itemData(self._llm_api_profile_combo.currentIndex()) or self._llm_api_profile_name.text().strip()
        if not name:
            return False
        previous_values = {
            "llm_api_profiles": self._cfg.get("llm_api_profiles"),
            "llm_active_api_profile": self._cfg.get("llm_active_api_profile"),
        }
        profiles = [p for p in self._normalized_llm_api_profiles() if p["name"] != name]
        self._cfg.set("llm_api_profiles", profiles)
        if self._cfg.get("llm_active_api_profile", "") == name:
            self._cfg.set("llm_active_api_profile", "")
        try:
            _require_config_saved(self._cfg)
            self._llm_api_profile_name.clear()
            self._reload_llm_api_profiles()
            self._update_current_llm_api_profile_label()
            InfoBar.success(
                _tr("SettingsWindow.llm_api_profile_deleted_title", default="档案已删除"),
                _tr("SettingsWindow.llm_api_profile_deleted_content", default="API 配置档案已删除。"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return True
        except Exception as exc:
            for key, value in previous_values.items():
                self._cfg.set(key, value)
            InfoBar.error(
                _tr("SettingsWindow.llm_save_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False

    def _on_llm_api_mode_changed(self, *_args):
        responses = self._llm_api_mode.currentData() == "responses"
        api_url = self._llm_api_url.text().strip()
        if responses:
            placeholder = "https://api.openai.com/v1/responses"
            if api_url and not self._supports_openai_responses_api(api_url):
                hint = _tr("SettingsWindow.llm_api_url_hint_responses_fallback")
            else:
                hint = _tr("SettingsWindow.llm_api_url_hint_responses")
        else:
            placeholder = _tr("SettingsWindow.llm_api_url_placeholder")
            hint = _tr("SettingsWindow.llm_api_url_hint_chat_tools")
        self._llm_api_url.setPlaceholderText(placeholder)
        self._llm_api_url.setAccessibleDescription(hint)
        self._llm_api_url_hint.setText(hint)

    def _on_llm_web_search_enabled_changed(self, enabled: bool):
        self._llm_web_search_engine.setEnabled(bool(enabled))
        self._llm_web_search_show_sources.setEnabled(bool(enabled))

    def _on_llm_custom_system_prompt_enabled_changed(self, enabled: bool):
        self._llm_custom_system_prompt.setEnabled(bool(enabled))

    def _supports_openai_responses_api(self, api_url: str) -> bool:
        from bandori_llm.llm_api_compat import supports_openai_responses_api

        return supports_openai_responses_api(api_url)

    def _effective_llm_api_mode(self) -> str:
        mode = self._llm_api_mode.itemData(self._llm_api_mode.currentIndex())
        if mode == "responses" and self._supports_openai_responses_api(self._llm_api_url.text().strip()):
            return "responses"
        return "chat_completions"

    def _save_llm_config(self, source: str = "llm", show_info: bool = True, *, include_receiver=True) -> bool:
        if not self._cfg or not self._llm_config_widgets_ready():
            return True
        try:
            if include_receiver:
                self._cfg.set("llm_api_url", self._llm_api_url.text().strip())
                self._cfg.set("llm_api_key", self._llm_api_key.text().strip())
                self._cfg.set("llm_model_id", self._llm_model_id.text().strip())
                self._cfg.set("llm_aux_api_url", self._llm_aux_api_url.text().strip())
                self._cfg.set("llm_aux_api_key", self._llm_aux_api_key.text().strip())
                self._cfg.set("llm_aux_model_id", self._llm_aux_model_id.text().strip())
            aux_thinking_idx = self._llm_aux_enable_thinking.currentIndex()
            if aux_thinking_idx == 1:
                self._cfg.set("llm_aux_enable_thinking", True)
            elif aux_thinking_idx == 2:
                self._cfg.set("llm_aux_enable_thinking", False)
            else:
                self._cfg.set("llm_aux_enable_thinking", None)
            self._cfg.set("llm_aux_vision_fallback_enabled", self._llm_aux_vision_fallback_enabled.isChecked())
            self._cfg.set("llm_live2d_outfit_recognition_enabled", self._llm_live2d_outfit_recognition_enabled.isChecked())
            self._cfg.set("llm_api_mode", self._llm_api_mode.itemData(self._llm_api_mode.currentIndex()) or "chat_completions")
            self._cfg.set("llm_web_search_enabled", self._llm_web_search_enabled.isChecked())
            self._cfg.set("llm_web_search_engine", self._llm_web_search_engine.itemData(self._llm_web_search_engine.currentIndex()) or "bing_cn")
            self._cfg.set("llm_web_search_show_sources", self._llm_web_search_show_sources.isChecked())
            self._cfg.set("llm_web_fetch_enabled", self._llm_web_fetch_enabled.isChecked())
            self._cfg.set("llm_auto_continue_enabled", self._llm_auto_continue_enabled.isChecked())
            self._cfg.set("llm_auto_continue_max_turns", self._llm_auto_continue_max_turns.value())
            self._cfg.set(
                "llm_chat_history_message_limit",
                self._history_message_limit_config_value(
                    self._llm_chat_history_message_limit.value()
                ),
            )
            self._cfg.set(
                "llm_compact_history_message_limit",
                self._history_message_limit_config_value(
                    self._llm_compact_history_message_limit.value()
                ),
            )
            self._cfg.set("llm_cross_chat_history_enabled", self._llm_cross_chat_history_enabled.isChecked())
            self._cfg.set("llm_custom_system_prompt_enabled", self._llm_custom_system_prompt_enabled.isChecked())
            self._cfg.set("llm_custom_system_prompt", self._llm_custom_system_prompt.toPlainText().strip())
            pov_mode = self._pov_mode.itemData(self._pov_mode.currentIndex()) or "off"
            avatar_color = self._selected_avatar_color()
            if pov_mode == "role":
                profile_user_name = self._saved_user_name.strip()
                user_name = self._pov_role_character.currentText().strip()
            else:
                self._saved_user_name = self._user_name.text().strip()
                profile_user_name = self._saved_user_name
                user_name = profile_user_name
            if hasattr(self._cfg, "sync_active_user_profile"):
                self._cfg.sync_active_user_profile(profile_user_name, avatar_color, self._user_avatar_path_pending)
            self._cfg.set("user_name", user_name)
            self._cfg.set("pov_mode", pov_mode)
            self._cfg.set("pov_custom_prompt", self._pov_custom_prompt.toPlainText().strip())
            self._cfg.set("pov_role_character", self._pov_role_character.itemData(self._pov_role_character.currentIndex()) or "")
            self._cfg.set("user_avatar_path", self._user_avatar_path_pending)
            self._cfg.set("user_avatar_color", avatar_color)
            thinking_idx = self._llm_enable_thinking.currentIndex()
            if thinking_idx == 1:
                self._cfg.set("llm_enable_thinking", True)
            elif thinking_idx == 2:
                self._cfg.set("llm_enable_thinking", False)
            else:
                self._cfg.set("llm_enable_thinking", None)
            self._cfg.set("llm_show_reasoning", self._llm_show_reasoning.isChecked())
            active_profile = self._cfg.get("llm_active_api_profile", "")
            if include_receiver:
                active_profile = self._matching_llm_api_profile_name()
                self._cfg.set("llm_active_api_profile", active_profile)
            if not self._config_save_deferred():
                _require_config_saved(self._cfg)
                self._reload_user_profile_combo(self._cfg.get("active_user_profile", ""))
                self._refresh_memory_page()
                self._reload_llm_api_profiles(active_profile)
                self._update_current_llm_api_profile_label()
            if show_info and hasattr(self, "_user_profile_settings_data"):
                self.settings_changed.emit(self._user_profile_settings_data())
            if show_info:
                title_key = "SettingsWindow.pov_saved_title" if source == "pov" else "SettingsWindow.llm_saved_title"
                content_key = "SettingsWindow.pov_saved_content" if source == "pov" else "SettingsWindow.llm_saved_content"
                InfoBar.success(
                    _tr(title_key),
                    _tr(content_key),
                    duration=2000,
                    position=InfoBarPosition.TOP,
                    parent=self,
                )
            return True
        except Exception as exc:
            if show_info:
                bar = InfoBar.error(
                    _tr("SettingsWindow.llm_save_failed_title", default="保存失败"),
                    str(exc), duration=-1, position=InfoBarPosition.TOP, parent=self,
                )
                QTimer.singleShot(4000, bar, bar.close)
            return False

    def _test_connection(self):
        api_url = self._llm_api_url.text().strip()
        api_key = self._llm_api_key.text().strip()
        model_id = self._llm_model_id.text().strip()
        self._start_llm_connection_test(api_url, api_key, model_id, "main")

    def _test_aux_connection(self):
        api_url = self._llm_aux_api_url.text().strip() or self._llm_api_url.text().strip()
        api_key = self._llm_aux_api_key.text().strip() or self._llm_api_key.text().strip()
        model_id = self._llm_aux_model_id.text().strip() or self._llm_model_id.text().strip()
        self._start_llm_connection_test(api_url, api_key, model_id, "aux")

    def _start_llm_connection_test(self, api_url: str, api_key: str, model_id: str, target: str = "main"):
        if not api_url or not api_key or not model_id:
            InfoBar.warning(
                _tr("SettingsWindow.llm_missing_config_title"),
                _tr("SettingsWindow.llm_missing_config_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return

        if hasattr(self, '_test_worker') and self._test_worker is not None:
            if self._test_worker.isRunning():
                self._retire_settings_worker(self._test_worker)

        api_mode = self._effective_llm_api_mode() if hasattr(self, "_llm_api_mode") else "chat_completions"
        self._test_connection_target = target
        self._test_worker = TestConnectionWorker(api_url, api_key, model_id, api_mode, parent=self)
        self._test_worker._bandori_target = target
        self._test_worker.succeeded.connect(self._on_test_finished)
        self._test_worker.error.connect(self._on_test_error)
        self._test_worker.start()

    def _on_test_finished(self):
        worker = self.sender()
        if worker is not getattr(self, "_test_worker", None):
            return
        self._test_worker = None
        target = getattr(worker, "_bandori_target", "main")
        if target == "aux":
            content = _tr(
                "SettingsWindow.llm_aux_connected_content",
                default="辅助模型连接测试成功。",
            )
        else:
            content = _tr("SettingsWindow.llm_connected_content")
        InfoBar.success(
            _tr("SettingsWindow.llm_connected_title"),
            content,
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _on_test_error(self, msg: str):
        worker = self.sender()
        if worker is getattr(self, "_test_worker", None):
            self._test_worker = None
        elif worker is getattr(self, "_fetch_worker", None):
            self._fetch_worker = None
        else:
            return
        target = getattr(worker, "_bandori_target", "main")
        if target == "aux":
            msg = _tr(
                "SettingsWindow.llm_aux_connection_failed_prefix",
                default="辅助模型连接失败：",
            ) + msg
        InfoBar.error(
            _tr("SettingsWindow.llm_connection_failed_title"),
            msg,
            duration=3000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _fetch_models(self, target_input=None):
        is_aux_target = target_input is self._llm_aux_model_id
        api_url = (self._llm_aux_api_url.text().strip() if is_aux_target else "") or self._llm_api_url.text().strip()
        api_key = (self._llm_aux_api_key.text().strip() if is_aux_target else "") or self._llm_api_key.text().strip()

        if not api_url or not api_key:
            InfoBar.warning(
                _tr("SettingsWindow.llm_missing_api_title"),
                _tr("SettingsWindow.llm_missing_api_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return

        models_url = models_api_url(api_url)

        if hasattr(self, '_fetch_worker') and self._fetch_worker is not None:
            if self._fetch_worker.isRunning():
                self._retire_settings_worker(self._fetch_worker)

        self._fetch_worker = FetchModelsWorker(models_url, api_key, parent=self)
        self._fetch_worker._bandori_target = "aux" if is_aux_target else "main"
        self._fetch_worker._bandori_target_input = target_input or self._llm_model_id
        self._fetch_worker.finished.connect(self._on_models_fetched)
        self._fetch_worker.error.connect(self._on_test_error)
        self._fetch_worker.start()

    def _on_models_fetched(self, models: list[str]):
        worker = self.sender()
        if worker is not getattr(self, "_fetch_worker", None):
            return
        self._fetch_worker = None
        target = getattr(worker, "_bandori_target_input", self._llm_model_id)
        if target is self._llm_aux_model_id:
            list_widget = self._llm_aux_model_list
            list_layout = self._llm_aux_model_list_layout
            label = self._llm_aux_model_combo_label
            scroll = self._llm_aux_model_scroll
        else:
            list_widget = self._llm_primary_model_list
            list_layout = self._llm_primary_model_list_layout
            label = self._llm_primary_model_combo_label
            scroll = self._llm_primary_model_scroll

        while list_layout.count():
            item = list_layout.takeAt(0)
            if item and item.widget():
                item.widget().deleteLater()

        for model_name in models:
            btn = QPushButton(model_name, list_widget)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(model_name)
            btn.setFixedHeight(34)
            # Bind the correct input to each result. Both lists remain usable
            # for trying another model without repeating the network request.
            btn.clicked.connect(lambda checked, mn=model_name: target.setText(mn))
            list_layout.addWidget(btn)
        stagger_in(list_layout.itemAt(i).widget() for i in range(list_layout.count()))
        list_layout.addStretch()

        label.setText(_tr("SettingsWindow.llm_available_models" if models else "SettingsWindow.llm_models_empty"))
        label.show()
        scroll.setVisible(bool(models))
