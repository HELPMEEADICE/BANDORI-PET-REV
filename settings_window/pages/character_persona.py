from settings_window.transactions import commit_settings, config_action
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QThread
from PySide6.QtGui import QKeySequence

from bandori_core.character_persona_manager import (
    CHARACTER_PERSONA_ACTIVE_KEY,
    CHARACTER_PERSONA_PRESETS_KEY,
    new_persona_id,
    normalize_character_persona_active,
    normalize_character_persona_presets,
    now_iso,
    persona_title_from_prompt,
)
from bandori_llm.character_prompts import default_character_persona_prompt
from bandori_models.collections_data import is_revue
from settings_window.constants import (
    BodyLabel, QFileDialog, FluentContextTextEdit, FluentIcon, InfoBar, InfoBarPosition,
    PrimaryPushButton, PushButton, QGridLayout, QHBoxLayout, QMessageBox, Qt,
    QWidget, _fluent_scrollbar_qss, _tr, isDarkTheme,
)
from settings_window.setting_cards import SettingsGroup, SettingsNameComboBox, page_layout, setting_hint
from settings_window.widgets import FluentContextLineEdit
from settings_window.workers import start_settings_worker
from qfluentwidgets import TransparentToolButton


class _PersonaPreviewWorker(QThread):
    def __init__(self, character):
        super().__init__()
        self.character = character
        self.text = ""
        self.error = ""

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            # The shared Rust store reads files with the GIL released. Never
            # pass GUI objects or the mutable settings model into this thread.
            self.text = default_character_persona_prompt(self.character)
        except (OSError, RuntimeError, ValueError) as error:
            self.error = str(error)


class CharacterPersonaPageMixin:

    def _build_character_persona_page(self):
        page = self._make_theme_widget(QWidget())
        page.setObjectName("characterPersonaPage")
        layout = page_layout(
            page, _tr("SettingsWindow.character_persona_title"), _tr("SettingsWindow.character_persona_subtitle"),
            accent="#d946ef", name="CharacterPersona",
        )
        self._build_persona_selector(layout)
        self._build_persona_editor(layout)
        preview = self._character_persona_preview_group = SettingsGroup(
            layout, _tr("SettingsWindow.character_persona_default_preview"), FluentIcon.VIEW, collapsible=True,
        )
        reader = self._character_persona_default_preview = FluentContextTextEdit(preview.body)
        reader.setAccessibleName(preview.accessibleName())
        reader.setReadOnly(True)
        reader.setTabChangesFocus(True)
        reader.setFixedHeight(188)
        reader.setPlaceholderText(_tr("SettingsWindow.character_persona_no_preview"))
        preview.body_layout.addWidget(reader)

        self._style_character_persona_inputs()
        self._connect_theme_changed(self._style_character_persona_inputs)
        self._reload_character_persona_page()
        return page

    def _build_persona_selector(self, layout):
        group = SettingsGroup(
            layout, _tr("SettingsWindow.character_persona_selection"), FluentIcon.PEOPLE,
            summary=_tr("SettingsWindow.character_persona_hint"),
        )
        row = QGridLayout()
        row.setHorizontalSpacing(8)
        row.setVerticalSpacing(5)
        character = self._character_persona_character = SettingsNameComboBox(group.body)
        preset = self._character_persona_preset = SettingsNameComboBox(group.body)
        for col, (combo, key) in enumerate(((character, "character"), (preset, "preset"))):
            name = _tr(f"SettingsWindow.character_persona_{key}")
            combo.setAccessibleName(name)
            label = BodyLabel(name, group.body)
            label.setWordWrap(True)
            row.addWidget(label, 0, col)
            row.addWidget(combo, 1, col)
            row.setColumnStretch(col, 2 if col == 0 else 3)
        for char_key in self._model_manager.characters:
            character.add_choice(self._model_manager.get_display_name(char_key), char_key)
        character.currentIndexChanged.connect(self._on_character_persona_character_changed)
        preset.setAccessibleDescription(group.summary.text())
        preset.currentIndexChanged.connect(self._on_character_persona_preset_selected)
        delete = self._character_persona_delete = TransparentToolButton(FluentIcon.DELETE, group.body)
        delete.setFixedSize(36, 36)
        delete.setAccessibleName(_tr("SettingsWindow.character_persona_delete"))
        delete.setToolTip(delete.accessibleName())
        delete.clicked.connect(self._delete_character_persona_current)
        row.addWidget(delete, 1, 2)
        group.body_layout.addLayout(row)

    def _build_persona_editor(self, layout):
        editor = self._character_persona_editor = SettingsGroup(
            layout, _tr("SettingsWindow.character_persona_editor"), FluentIcon.EDIT,
        )
        title = self._character_persona_title = FluentContextLineEdit(editor.body)
        title.setObjectName("characterPersonaTitleInput")
        title.setFixedHeight(36)
        title.setPlaceholderText(_tr("SettingsWindow.character_persona_name_placeholder"))
        editor.add_field(_tr("SettingsWindow.character_persona_name"), title)

        heading = QHBoxLayout()
        label = BodyLabel(_tr("SettingsWindow.character_persona_prompt"), editor.body)
        label.setWordWrap(True)
        heading.addWidget(label, 1)
        load = self._character_persona_import = PushButton(
            FluentIcon.FOLDER, _tr("SettingsWindow.character_persona_import"), editor.body,
        )
        load.setFixedHeight(36)
        load.setToolTip(_tr("SettingsWindow.character_persona_import_hint"))
        load.setAccessibleDescription(load.toolTip())
        load.clicked.connect(self._import_character_persona_documents)
        heading.addWidget(load)
        editor.body_layout.addLayout(heading)

        prompt = self._character_persona_prompt = FluentContextTextEdit(editor.body)
        prompt.setFixedHeight(220)
        prompt.setTabChangesFocus(True)
        prompt.setAcceptRichText(False)
        prompt.setPlaceholderText(_tr("SettingsWindow.character_persona_prompt_placeholder"))
        prompt.setAccessibleName(label.text())
        editor.body_layout.addWidget(prompt)

        self._character_persona_status = setting_hint("", editor.body)
        editor.body_layout.addWidget(self._character_persona_status)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        save_new = self._character_persona_save_new = PushButton(
            FluentIcon.SAVE_AS, _tr("SettingsWindow.character_persona_save_new"), editor.body,
        )
        save_new.setFixedHeight(36)
        save_new.clicked.connect(self._save_character_persona_as_new)
        actions.addWidget(save_new, 1)
        save = self._character_persona_save = PrimaryPushButton(
            FluentIcon.SAVE, _tr("SettingsWindow.character_persona_update"), editor.body,
        )
        save.setFixedHeight(36)
        save.setShortcut(QKeySequence.StandardKey.Save)
        save.setToolTip(save.shortcut().toString(QKeySequence.SequenceFormat.NativeText))
        save.clicked.connect(self._save_character_persona_current)
        actions.addWidget(save, 1)
        editor.body_layout.addLayout(actions)

        title.textChanged.connect(self._refresh_persona_status)
        prompt.textChanged.connect(self._refresh_persona_status)

    def _style_character_persona_inputs(self):
        dark = isDarkTheme()
        style = f"""
            QLineEdit, QTextEdit {{
                background: {"#282828" if dark else "#ffffff"};
                color: {"#e8e8e8" if dark else "#171717"};
                border: 1px solid {"#505050" if dark else "#d0d0d0"};
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 14px;
            }}
            QLineEdit:focus, QTextEdit:focus {{
                border-color: {"#c2c6cb" if dark else "#54595f"};
            }}
            {_fluent_scrollbar_qss(dark=dark)}
        """
        self._character_persona_title.setStyleSheet(style)
        self._character_persona_prompt.setStyleSheet(style)
        self._character_persona_default_preview.setStyleSheet(style)

    def _character_persona_character_key(self) -> str:
        if not hasattr(self, "_character_persona_character"):
            return ""
        return self._character_persona_character.itemData(self._character_persona_character.currentIndex()) or ""

    def _character_persona_preset_id(self) -> str:
        if not hasattr(self, "_character_persona_preset"):
            return ""
        return self._character_persona_preset.itemData(self._character_persona_preset.currentIndex()) or ""

    def _character_persona_presets(self) -> dict[str, list[dict]]:
        return normalize_character_persona_presets(
            self._cfg.get(CHARACTER_PERSONA_PRESETS_KEY, {}) if self._cfg else {}
        )

    def _character_persona_active(self) -> dict[str, str]:
        return normalize_character_persona_active(
            self._cfg.get(CHARACTER_PERSONA_ACTIVE_KEY, {}) if self._cfg else {}
        )

    @config_action
    def _save_character_persona_data(self, presets: dict[str, list[dict]], active: dict[str, str]):
        if not self._cfg:
            return False
        previous_presets = self._cfg.get(CHARACTER_PERSONA_PRESETS_KEY, {})
        previous_active = self._cfg.get(CHARACTER_PERSONA_ACTIVE_KEY, {})
        self._cfg.set(CHARACTER_PERSONA_PRESETS_KEY, presets)
        self._cfg.set(CHARACTER_PERSONA_ACTIVE_KEY, active)
        try:
            yield commit_settings(self)
        except Exception as exc:
            self._cfg.set(CHARACTER_PERSONA_PRESETS_KEY, previous_presets)
            self._cfg.set(CHARACTER_PERSONA_ACTIVE_KEY, previous_active)
            InfoBar.error(
                _tr("SettingsWindow.character_persona_failed_title", default="保存失败"),
                str(exc),
                duration=4000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return False
        return True

    def _reload_character_persona_page(self):
        if not hasattr(self, "_character_persona_character"):
            return
        current = (self._current_char or self._cfg.get("character", "")) if self._cfg else self._current_char
        combo = self._character_persona_character
        index = combo.findData(current)
        if index >= 0:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(index)
        self._reload_character_persona_for_current_character()

    def _reload_character_persona_for_current_character(self):
        character = self._character_persona_character_key()
        presets = self._character_persona_presets().get(character, [])
        active_id = self._character_persona_active().get(character, "")
        combo = self._character_persona_preset
        with QSignalBlocker(combo):
            combo.clear()
            combo.add_choice(_tr("SettingsWindow.character_persona_use_default"), "")
            for preset in presets:
                combo.add_choice(preset["title"], preset["id"])
            combo.setCurrentIndex(max(0, combo.findData(active_id)))

        self._request_persona_preview(character)
        self._character_persona_preview_group.setSummary(_tr(
            "SettingsWindow.character_persona_default_source",
            folder="revue_starlight_characters" if is_revue(character) else "characters",
        ))
        self._load_character_persona_editor()

    def _request_persona_preview(self, character):
        if getattr(self, "_persona_preview_character", None) != character:
            self._character_persona_default_preview.clear()
            self._persona_preview_character = character
        # While a disk read is in progress keep only the newest selection.
        # The finished handler also checks identity on close and A -> B -> A.
        if getattr(self, "_persona_preview_worker", None) is not None:
            self._persona_preview_pending = character
            return
        self._persona_preview_pending = None
        worker = self._persona_preview_worker = _PersonaPreviewWorker(character)
        worker.finished.connect(self._on_persona_preview_finished, Qt.ConnectionType.QueuedConnection)
        start_settings_worker(self, worker)

    def _on_persona_preview_finished(self):
        worker = self.sender()
        if worker is None or self._persona_preview_worker is not worker:
            return
        self._persona_preview_worker = None
        pending = self._persona_preview_pending
        if pending is not None:
            self._request_persona_preview(pending)
            return
        if worker.character != self._character_persona_character_key():
            return
        reader = self._character_persona_default_preview
        reader.setPlainText(worker.text)
        reader.setToolTip(worker.error)

    def _load_character_persona_editor(self):
        character = self._character_persona_character_key()
        preset_id = self._character_persona_preset_id()
        presets = self._character_persona_presets().get(character, [])
        preset = next((p for p in presets if p["id"] == preset_id), {})
        # Saving a long prompt should not reset the caret, scroll position or undo history.
        same_preset = (
            getattr(self, "_persona_loaded_character", None) == character
            and self._persona_loaded_preset == preset_id
        )
        self._persona_loaded_character = character
        self._persona_loaded_preset = preset_id
        with QSignalBlocker(self._character_persona_title), QSignalBlocker(self._character_persona_prompt):
            title, prompt = self._persona_draft()
            if not same_preset or title != preset.get("title", ""):
                self._character_persona_title.setText(preset.get("title", ""))
                self._character_persona_title.setCursorPosition(0)
            if not same_preset or prompt != preset.get("prompt", ""):
                self._character_persona_prompt.setPlainText(preset.get("prompt", ""))
        self._persona_baseline = self._persona_draft()
        self._character_persona_delete.setEnabled(bool(preset_id))
        self._character_persona_save_new.setVisible(bool(preset_id))
        self._character_persona_editor.setSummary(_tr(
            "SettingsWindow.character_persona_edit_hint" if preset_id else "SettingsWindow.character_persona_create_hint"
        ))
        self._refresh_persona_status()

    def _persona_draft(self):
        return self._character_persona_title.text(), self._character_persona_prompt.toPlainText()

    def _refresh_persona_status(self):
        draft = self._persona_draft()
        key = "SettingsWindow.character_persona_count"
        if draft != self._persona_baseline:
            key = "SettingsWindow.character_persona_unsaved_count"
        self._character_persona_status.setText(_tr(key, count=len(draft[1])))

    def _confirm_persona_discard(self):
        if self._persona_draft() == self._persona_baseline:
            return True
        return QMessageBox.question(
            self, _tr("SettingsWindow.character_persona_discard_title"), _tr("SettingsWindow.character_persona_discard"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _on_character_persona_character_changed(self, _index: int):
        if not self._confirm_persona_discard():
            combo = self._character_persona_character
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(self._persona_loaded_character))
            return
        self._reload_character_persona_for_current_character()

    @config_action
    def _on_character_persona_preset_selected(self, _index: int):
        character = self._character_persona_character_key()
        preset_id = self._character_persona_preset_id()
        active = self._character_persona_active()
        if preset_id:
            active[character] = preset_id
        else:
            active.pop(character, None)
        if not self._confirm_persona_discard() or not (yield self._save_character_persona_data(
            self._character_persona_presets(), active
        )):
            combo = self._character_persona_preset
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(self._persona_loaded_preset))
            return
        self._load_character_persona_editor()

    def _current_character_persona_payload(self) -> tuple[str, str, str]:
        character = self._character_persona_character_key()
        prompt = self._character_persona_prompt.toPlainText().strip()
        title = self._character_persona_title.text().strip() or persona_title_from_prompt(prompt)
        return character, title, prompt

    def _warn_empty_character_persona(self):
        InfoBar.warning(
            _tr("SettingsWindow.character_persona_empty_title", default="无法保存"),
            _tr("SettingsWindow.character_persona_empty_content", default="请先填写人格提示词。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    @config_action
    def _save_character_persona_as_new(self):
        character, title, prompt = self._current_character_persona_payload()
        if not character or not prompt:
            self._warn_empty_character_persona()
            return
        presets = self._character_persona_presets()
        active = self._character_persona_active()
        ts = now_iso()
        preset = {
            "id": new_persona_id(),
            "title": title,
            "prompt": prompt,
            "created_at": ts,
            "updated_at": ts,
        }
        presets.setdefault(character, []).append(preset)
        active[character] = preset["id"]
        if not (yield self._save_character_persona_data(presets, active)):
            return
        self._reload_character_persona_for_current_character()
        self._show_character_persona_saved()

    @config_action
    def _save_character_persona_current(self):
        character, title, prompt = self._current_character_persona_payload()
        if not character or not prompt:
            self._warn_empty_character_persona()
            return
        preset_id = self._character_persona_preset_id()
        if not preset_id:
            self._save_character_persona_as_new()
            return
        presets = self._character_persona_presets()
        active = self._character_persona_active()
        updated = False
        for preset in presets.get(character, []):
            if preset["id"] == preset_id:
                preset["title"] = title
                preset["prompt"] = prompt
                preset["updated_at"] = now_iso()
                updated = True
                break
        if not updated:
            self._save_character_persona_as_new()
            return
        active[character] = preset_id
        if not (yield self._save_character_persona_data(presets, active)):
            return
        self._reload_character_persona_for_current_character()
        self._show_character_persona_saved()

    @config_action
    def _delete_character_persona_current(self):
        character = self._character_persona_character_key()
        preset_id = self._character_persona_preset_id()
        if not character or not preset_id:
            return
        if QMessageBox.warning(
            self, _tr("SettingsWindow.character_persona_delete"), _tr("SettingsWindow.character_persona_confirm_delete"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        presets = self._character_persona_presets()
        active = self._character_persona_active()
        presets[character] = [preset for preset in presets.get(character, []) if preset["id"] != preset_id]
        if not presets[character]:
            presets.pop(character, None)
        if active.get(character) == preset_id:
            active.pop(character, None)
        if not (yield self._save_character_persona_data(presets, active)):
            return
        self._reload_character_persona_for_current_character()
        InfoBar.success(
            _tr("SettingsWindow.character_persona_deleted_title", default="已删除"),
            _tr("SettingsWindow.character_persona_deleted_content", default="已删除所选人格预设，并回退默认人格。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _import_character_persona_documents(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            _tr("SettingsWindow.character_persona_import_title", default="导入人格提示词"),
            "",
            _tr("SettingsWindow.character_persona_import_filter", default="Text files (*.md *.txt)"),
        )
        if not paths:
            return
        texts = []
        failed = []
        for path in sorted(paths):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                if content:
                    texts.append((path, content))
            except Exception:
                failed.append(path)
        if not texts:
            InfoBar.warning(
                _tr("SettingsWindow.character_persona_import_empty_title", default="导入失败"),
                _tr("SettingsWindow.character_persona_import_empty_content", default="没有读取到可用的文本内容。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        if not self._confirm_persona_discard():
            return
        merged = "\n\n".join(f"# {Path(path).name}\n\n{content}" for path, content in texts)
        default_title = Path(texts[0][0]).stem
        if len(texts) > 1:
            default_title = _tr("SettingsWindow.character_persona_import_name", name=default_title, count=len(texts) - 1)
        self._character_persona_title.setText(default_title)
        self._character_persona_prompt.setPlainText(merged)
        self._character_persona_prompt.setFocus()
        if failed:
            InfoBar.warning(
                _tr("SettingsWindow.character_persona_import_partial_title", default="部分导入"),
                _tr("SettingsWindow.character_persona_import_partial_content", default="部分文件读取失败，已导入可读取的文本。"),
                duration=2500,
                position=InfoBarPosition.TOP,
                parent=self,
            )

    def _show_character_persona_saved(self):
        InfoBar.success(
            _tr("SettingsWindow.character_persona_saved_title", default="已保存"),
            _tr("SettingsWindow.character_persona_saved_content", default="角色人格预设已保存并启用。"),
            duration=2000,
            position=InfoBarPosition.TOP,
            parent=self,
        )
