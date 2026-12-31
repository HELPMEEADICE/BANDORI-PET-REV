from settings_window.transactions import commit_settings, config_action
from qfluentwidgets import ToolButton

from settings_window.constants import *
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, SettingsNameComboBox, page_layout, setting_hint
from settings_window.widgets import *


class POVPageMixin:

    def _build_pov_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("povPage")
        layout = page_layout(
            page, _tr("SettingsWindow.pov_title"), _tr("SettingsWindow.pov_subtitle"),
            accent="#ec4899", name="PovPage",
        )
        self._build_pov_identity(layout)
        self._build_pov_personas(layout)
        self._pov_save_btn = PrimaryPushButton(FluentIcon.SAVE, _tr("SettingsWindow.pov_save"), page)
        self._pov_save_btn.setFixedHeight(36)
        self._pov_save_btn.clicked.connect(lambda: self._save_llm_config("pov"))
        layout.addWidget(self._pov_save_btn)
        self._build_pov_profile(layout)
        self._pov_mode.currentIndexChanged.connect(self._on_pov_mode_changed)
        self._on_pov_mode_changed(self._pov_mode.currentIndex())
        return page

    def _build_pov_identity(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.pov_identity"), FluentIcon.CHAT)
        self._pov_mode = SettingsComboBox(group.body)
        self._pov_mode.addItem(_tr("SettingsWindow.pov_mode_off"), userData="off")
        self._pov_mode.addItem(_tr("SettingsWindow.pov_mode_custom"), userData="custom")
        self._pov_mode.addItem(_tr("SettingsWindow.pov_mode_role"), userData="role")
        self._pov_mode.setFixedSize(180, 36)
        self._pov_mode_hint = group.add_row(
            _tr("SettingsWindow.pov_mode"), self._pov_mode, _tr("SettingsWindow.pov_off_hint"),
        )
        self._pov_role_character = SettingsNameComboBox(group.body)
        self._pov_role_character.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._pov_role_character.setFixedWidth(180)
        for char_key in self._model_manager.characters:
            self._pov_role_character.addItem(
                self._model_manager.get_display_name(char_key), userData=char_key,
            )
        self._pov_role_character.currentIndexChanged.connect(self._sync_role_display_name)
        group.add_row(_tr("SettingsWindow.pov_role_character"), self._pov_role_character)

    def _build_pov_personas(self, layout):
        group = self._pov_personas = SettingsGroup(
            layout, _tr("SettingsWindow.pov_mode_custom"), FluentIcon.EDIT, collapsible=True,
        )
        self._pov_persona_combo = SettingsNameComboBox(group.body)
        self._pov_persona_combo.currentIndexChanged.connect(self._on_pov_persona_selected)
        delete = self._delete_persona_btn = ToolButton(FluentIcon.DELETE, group.body)
        delete.setFixedSize(36, 36)
        delete.setToolTip(_tr("SettingsWindow.pov_delete_persona"))
        delete.setAccessibleName(delete.toolTip())
        delete.setEnabled(False)
        delete.clicked.connect(self._delete_current_pov_persona)
        group.add_field(_tr("SettingsWindow.pov_saved_personas"), self._pov_persona_combo, action=delete)

        self._pov_custom_prompt = FluentContextTextEdit(group.body)
        self._pov_custom_prompt.setPlaceholderText(_tr("SettingsWindow.pov_custom_prompt_placeholder"))
        self._pov_custom_prompt.setFixedHeight(112)
        self._pov_custom_prompt.setAcceptRichText(False)
        self._pov_custom_prompt.setTabChangesFocus(True)
        group.add_field(_tr("SettingsWindow.pov_custom_prompt"), self._pov_custom_prompt)
        actions = QHBoxLayout()
        actions.setSpacing(12)
        actions.addWidget(setting_hint(_tr("SettingsWindow.pov_save_persona_hint"), group.body), 1)
        save = self._save_persona_btn = PushButton(FluentIcon.SAVE, _tr("SettingsWindow.pov_save_persona"), group.body)
        save.setFixedHeight(36)
        save.clicked.connect(self._save_current_pov_persona)
        actions.addWidget(save)
        group.body_layout.addLayout(actions)

    def _build_pov_profile(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.llm_profile"), FluentIcon.PEOPLE,
            summary=_tr("SettingsWindow.pov_profile_hint"),
        )
        self._user_profile_combo = SettingsNameComboBox(group.body)
        self._user_profile_combo.currentIndexChanged.connect(self._on_user_profile_selected)
        actions = QWidget(group.body)
        actions.setFixedHeight(36)
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        new = self._new_user_profile_btn = PushButton(FluentIcon.ADD, _tr("SettingsWindow.pov_user_profile_new"), actions)
        new.setFixedHeight(36)
        new.clicked.connect(self._create_user_profile)
        row.addWidget(new)
        delete = self._delete_user_profile_btn = ToolButton(FluentIcon.DELETE, actions)
        delete.setFixedSize(36, 36)
        delete.setToolTip(_tr("SettingsWindow.pov_user_profile_delete"))
        delete.setAccessibleName(delete.toolTip())
        delete.clicked.connect(self._confirm_delete_user_profile)
        row.addWidget(delete)
        group.add_field(_tr("SettingsWindow.pov_user_profile"), self._user_profile_combo, action=actions)

        self._user_name = FluentContextLineEdit(group.body)
        self._user_name.setPlaceholderText(_tr("SettingsWindow.llm_display_name_placeholder"))
        self._user_name.setFixedHeight(36)
        self._user_name.textChanged.connect(lambda _text: self._update_user_avatar_preview())
        group.add_field(_tr("SettingsWindow.llm_display_name"), self._user_name)
        group.divider()
        self._build_pov_avatar(group)

        save = self._save_user_profile_btn = PushButton(
            FluentIcon.SAVE, _tr("SettingsWindow.pov_user_profile_save"), group.body,
        )
        save.setFixedHeight(36)
        save.clicked.connect(lambda: self._save_active_user_profile(show_info=True))
        group.body_layout.addWidget(save)

    def _build_pov_avatar(self, group):
        avatar_row = QHBoxLayout()
        avatar_row.setSpacing(10)
        self._user_avatar_preview = QLabel(group.body)
        self._user_avatar_preview.setAccessibleName(_tr("SettingsWindow.llm_avatar_image"))
        self._user_avatar_preview.setFixedSize(44, 44)
        self._user_avatar_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        avatar_row.addWidget(self._user_avatar_preview)
        choose = PushButton(FluentIcon.PHOTO, _tr("SettingsWindow.pov_avatar_choose"), group.body)
        choose.setFixedHeight(36)
        choose.clicked.connect(self._choose_user_avatar)
        avatar_row.addWidget(choose)
        reset = self._user_avatar_reset_btn = PushButton(
            FluentIcon.RETURN, _tr("SettingsWindow.pov_avatar_reset"), group.body,
        )
        reset.setFixedHeight(36)
        reset.clicked.connect(self._reset_user_avatar)
        avatar_row.addWidget(reset)
        avatar_row.addStretch()
        group.body_layout.addLayout(avatar_row)

        self._avatar_colors = [
            (BANDORI_PRIMARY, "Bandori"),
            ("#e91e63", _tr("color.pink")),
            ("#9c27b0", _tr("color.purple")),
            ("#4caf50", _tr("color.green")),
            ("#ff9800", _tr("color.orange")),
            ("#f44336", _tr("color.red")),
            ("#00bcd4", _tr("color.cyan")),
            ("#607d8b", _tr("color.grey")),
        ]
        colors = QVBoxLayout()
        colors.setSpacing(6)
        label = BodyLabel(_tr("SettingsWindow.llm_avatar_color"), group.body)
        colors.addWidget(label)
        colors_row = QHBoxLayout()
        colors_row.setSpacing(8)
        self._avatar_color_btns: list[QPushButton] = []
        for color_hex, color_name in self._avatar_colors:
            btn = QPushButton("", group.body)
            btn.setFixedSize(30, 30)
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(color_name)
            btn.setAccessibleName(f"{label.text()} · {color_name}")
            btn.setProperty("avatar_color", color_hex)
            btn.clicked.connect(lambda checked, b=btn: self._on_avatar_color_clicked(b))
            self._avatar_color_btns.append(btn)
            colors_row.addWidget(btn)
        colors_row.addStretch()
        colors.addLayout(colors_row)
        group.body_layout.addLayout(colors)

    def _style_pov_inputs(self, style):
        dark = isDarkTheme()
        self._user_name.setStyleSheet(style + f"""
            QLineEdit:disabled {{
                background: {"#252525" if dark else "#f5f5f5"};
                color: {"#a7abb3" if dark else "#666c76"};
            }}
        """)
        self._pov_custom_prompt.setStyleSheet(style)
        self._style_avatar_buttons()
        self._update_user_avatar_preview()

    def _on_pov_mode_changed(self, index: int):
        mode = self._pov_mode.itemData(index) or "off"
        hint = {
            "off": _tr("SettingsWindow.pov_off_hint"),
            "custom": _tr("SettingsWindow.pov_custom_hint"),
            "role": _tr("SettingsWindow.pov_role_hint"),
        }[mode]
        self._pov_mode_hint.setText(hint)
        self._pov_mode.setAccessibleDescription(hint)
        self._pov_personas.setSummary("" if mode == "custom" else _tr("SettingsWindow.pov_persona_inactive"))
        self._pov_personas.setExpanded(mode == "custom")
        self._pov_role_character.setEnabled(mode == "role")
        # The loader also calls this handler after it selects the saved role.
        # Only snapshot on entry so a character name never replaces the user's.
        was_role = getattr(self, "_pov_role_active", False)
        self._pov_role_active = mode == "role"
        self._user_name.setEnabled(mode != "role")
        if mode == "role":
            if not was_role:
                self._saved_user_name = self._user_name.text().strip()
            self._sync_role_display_name()
        elif was_role:
            self._user_name.setText(self._saved_user_name)

    def _confirm_delete_user_profile(self):
        if self._confirm_pov_delete("SettingsWindow.pov_profile_confirm", self._user_profile_combo):
            self._delete_active_user_profile()

    def _confirm_pov_delete(self, key, combo):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(_tr("Common.delete"))
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(_tr(key, name=combo.currentText()))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        return dialog.exec() == QMessageBox.StandardButton.Yes

    def _normalized_pov_personas(self) -> list[dict]:
        if not self._cfg:
            return []
        raw_personas = self._cfg.get("pov_custom_personas", [])
        if not isinstance(raw_personas, list):
            return []
        personas = []
        seen_prompts = set()
        for item in raw_personas:
            if not isinstance(item, dict):
                continue
            prompt = str(item.get("prompt", "") or "").strip()
            if not prompt or prompt in seen_prompts:
                continue
            title = str(item.get("title", "") or "").strip() or self._pov_persona_title(prompt)
            personas.append({"title": title, "prompt": prompt})
            seen_prompts.add(prompt)
        return personas

    def _reload_pov_persona_combo(self):
        current_prompt = self._pov_custom_prompt.toPlainText().strip()
        self._pov_persona_combo.blockSignals(True)
        self._pov_persona_combo.clear()
        self._pov_persona_combo.addItem(_tr("SettingsWindow.pov_persona_new"), userData="")
        selected_index = 0
        for persona in self._normalized_pov_personas():
            self._pov_persona_combo.add_choice(persona["title"], persona["prompt"])
            if persona["prompt"] == current_prompt:
                selected_index = self._pov_persona_combo.count() - 1
        self._pov_persona_combo.setCurrentIndex(selected_index)
        self._pov_persona_combo.blockSignals(False)
        self._delete_persona_btn.setEnabled(selected_index > 0)

    def _on_pov_persona_selected(self, index: int):
        prompt = self._pov_persona_combo.itemData(index) or ""
        self._delete_persona_btn.setEnabled(bool(prompt))
        # Editing the library while using another mode must not switch identity.
        self._pov_custom_prompt.setPlainText(prompt)

    @staticmethod
    def _pov_persona_title(prompt: str) -> str:
        title = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
        if len(title) > 24:
            title = title[:24] + "..."
        return title or "Persona"

    @config_action
    def _save_current_pov_persona(self):
        if not self._cfg:
            return
        prompt = self._pov_custom_prompt.toPlainText().strip()
        if not prompt:
            InfoBar.warning(
                _tr("SettingsWindow.pov_persona_empty_title"),
                _tr("SettingsWindow.pov_persona_empty_content"),
                duration=2000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        personas = [p for p in self._normalized_pov_personas() if p.get("prompt") != prompt]
        personas.append({"title": self._pov_persona_title(prompt), "prompt": prompt})
        if not (yield self._persist_pov_personas(pov_custom_personas=personas, pov_custom_prompt=prompt)):
            return
        InfoBar.success(
            _tr("SettingsWindow.pov_persona_saved_title"),
            _tr("SettingsWindow.pov_persona_saved_content"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    @config_action
    def _delete_current_pov_persona(self):
        if not self._cfg:
            return
        prompt = self._pov_persona_combo.itemData(self._pov_persona_combo.currentIndex()) or ""
        if not prompt:
            return
        if not self._confirm_pov_delete("SettingsWindow.pov_persona_confirm", self._pov_persona_combo):
            return
        personas = [p for p in self._normalized_pov_personas() if p.get("prompt") != prompt]
        if not (yield self._persist_pov_personas(pov_custom_personas=personas)):
            return
        InfoBar.success(
            _tr("SettingsWindow.pov_persona_deleted_title"),
            _tr("SettingsWindow.pov_persona_deleted_content"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    @config_action
    def _persist_pov_personas(self, **changes):
        previous = {key: self._cfg.get(key) for key in changes}
        self._cfg.update(changes)
        try:
            yield commit_settings(self)
        except Exception as exc:
            self._cfg.update(previous)
            InfoBar.error(
                _tr("SettingsWindow.pov_persona_save_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False
        self._reload_pov_persona_combo()
        return True

    def _sync_role_display_name(self):
        if self._pov_mode.itemData(self._pov_mode.currentIndex()) != "role":
            return
        self._user_name.setText(self._pov_role_character.currentText())
