import re
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from bandori_models.collections_data import REVUE_PACKS, catalog as read_catalog, model_key, model_package_path
from bandori_models.model_manager import BAND_JSON, OUTFIT_JSON, has_valid_model_directory, model_lookup_dirs
from settings_window.constants import (
    MODELS_DIR, FluentIcon, InfoBar, InfoBarPosition, LineEdit, ModelManager,
    ProgressBar, PushButton, StrongBodyLabel, _tr, isDarkTheme,
)
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, page_layout, setting_hint
from settings_window.workers import ModelPackageDownloadWorker
from qfluentwidgets import ToolButton


def discover_download_model_sources(
    search_dirs=None,
    *,
    cancelled=None,
) -> dict[str, dict[str, list[Path]]]:
    """Return direct model package entries, retaining both archive and folder sources."""
    sources: dict[str, dict[str, list[Path]]] = {}
    for root in search_dirs if search_dirs is not None else model_lookup_dirs():
        if cancelled is not None and cancelled():
            break
        try:
            entries = sorted(Path(root).iterdir())
        except OSError:
            continue
        for entry in entries:
            if cancelled is not None and cancelled():
                return sources
            if entry.name.startswith(('.', '_')):
                continue
            if entry.is_file() and entry.suffix.lower() == '.zst':
                kind = 'archives'
                character = entry.stem
            elif entry.is_dir() and _contains_model_manifest(entry, cancelled=cancelled):
                kind = 'folders'
                character = entry.name
            else:
                continue
            character = model_key(entry.parent, character)
            if not character:
                continue
            source = sources.setdefault(character, {'archives': [], 'folders': []})
            resolved = entry.resolve()
            if resolved not in source[kind]:
                source[kind].append(resolved)
    return sources


def _contains_model_manifest(path: Path, *, cancelled=None) -> bool:
    if cancelled is not None and cancelled():
        return False
    try:
        return has_valid_model_directory(path)
    except OSError:
        return False


def _path_size(paths: list[Path], *, cancelled=None) -> int:
    total = 0
    for path in paths:
        if cancelled is not None and cancelled():
            break
        try:
            if path.is_file():
                total += path.stat().st_size
            elif path.is_dir():
                for child in path.rglob('*'):
                    if cancelled is not None and cancelled():
                        return total
                    try:
                        if child.is_file():
                            total += child.stat().st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def scan_download_model_sources(search_dirs=None, *, cancelled=None) -> dict[str, dict]:
    """Discover local model sources and calculate sizes away from the UI thread."""
    sources = discover_download_model_sources(search_dirs, cancelled=cancelled)
    for source in sources.values():
        if cancelled is not None and cancelled():
            return {}
        source['archive_size'] = _path_size(source['archives'], cancelled=cancelled)
        source['folder_size'] = _path_size(source['folders'], cancelled=cancelled)
    return sources


class DownloadManagerScanWorker(QThread):
    """Build a filesystem snapshot without blocking settings navigation."""

    def __init__(self, search_dirs=None, parent=None):
        super().__init__(parent)
        self._search_dirs = tuple(search_dirs) if search_dirs is not None else None
        self.sources = None

    def run(self):
        sources = scan_download_model_sources(
            self._search_dirs,
            cancelled=self.isInterruptionRequested,
        )
        if not self.isInterruptionRequested():
            self.sources = sources


def _format_file_size(size: int) -> str:
    amount = float(max(0, int(size)))
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if amount < 1024 or unit == 'TB':
            return f'{int(amount)} {unit}' if unit == 'B' else f'{amount:.1f} {unit}'
        amount /= 1024
    return f'{int(size)} B'


def _wrap_download_text(text: str) -> str:
    # QLabel otherwise treats a long model key or server URL as a minimum width.
    return re.sub(r'\S{15}(?=\S)', lambda part: part[0] + '\u200b', text)


class _DownloadsPage(QWidget):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep the search field readable with long translations or large text.
        direction = QHBoxLayout.Direction
        self.toolbar.setDirection(direction.TopToBottom if self.width() < 490 else direction.LeftToRight)


class DownloadManagementPageMixin:

    def _build_download_management_page(self):
        page = self._make_theme_widget(_DownloadsPage())
        page.setObjectName('downloadManagementPage')
        refresh = self._download_manager_refresh_btn = PushButton(
            FluentIcon.SYNC, _tr('SettingsWindow.download_management_refresh'), page,
        )
        refresh.setFixedHeight(36)
        refresh.clicked.connect(lambda: self._refresh_download_management_page(force=True))
        layout = page_layout(
            page, _tr('SettingsWindow.download_management_title'), _tr('SettingsWindow.download_management_subtitle'),
            name='DownloadManagement', accent='#ec4899', header_action=refresh,
        )
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        library = self._download_manager_library = SettingsGroup(
            layout, _tr('SettingsWindow.download_management_library'), FluentIcon.LIBRARY,
            summary=_tr('SettingsWindow.download_management_scanning'),
        )
        self._download_manager_summary = library.summary
        toolbar = page.toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        search = self._download_manager_search = LineEdit(library.body)
        search.setPlaceholderText(_tr('SettingsWindow.download_management_search'))
        search.setAccessibleName(search.placeholderText())
        search.setToolTip(search.placeholderText() + '  (Ctrl+F)')
        search.setCustomFocusedBorderColor('#54595f', '#c2c6cb')
        search.setClearButtonEnabled(True)
        search.setFixedHeight(36)
        search.setMinimumWidth(80)
        shortcut = QShortcut(QKeySequence.StandardKey.Find, page)
        shortcut.activated.connect(search.setFocus)
        shortcut.activated.connect(search.selectAll)
        toolbar.addWidget(search, 1)
        status = self._download_manager_filter = SettingsComboBox(library.body)
        status.setAccessibleName(_tr('SettingsWindow.download_management_filter'))
        for key in ('all', 'local', 'missing', 'active', 'failed'):
            status.addItem(_tr(f'SettingsWindow.download_management_filter_{key}'), userData=key)
        text_width = max(status.fontMetrics().horizontalAdvance(status.itemText(i)) for i in range(status.count()))
        status.setMinimumWidth(text_width + 56)
        status.setFixedHeight(36)
        filters = QHBoxLayout()
        filters.setSpacing(8)
        filters.addWidget(status, 1)
        folder = ToolButton(FluentIcon.FOLDER, library.body)
        folder.setFixedSize(36, 36)
        folder.setToolTip(_tr('SettingsWindow.download_management_open_folder'))
        folder.setAccessibleName(folder.toolTip())
        folder.clicked.connect(self._open_models_dir)
        filters.addWidget(folder)
        toolbar.addLayout(filters)
        library.body_layout.addLayout(toolbar)
        self._download_manager_empty = setting_hint('', library.body)
        self._download_manager_empty.hide()
        library.body_layout.addWidget(self._download_manager_empty)
        search.textChanged.connect(self._filter_download_manager)
        status.currentIndexChanged.connect(self._filter_download_manager)

        self._download_manager_list = QWidget(page)
        self._download_manager_list_layout = QVBoxLayout(self._download_manager_list)
        self._download_manager_list_layout.setContentsMargins(0, 0, 0, 0)
        self._download_manager_list_layout.setSpacing(12)
        layout.addWidget(self._download_manager_list)

        self._download_manager_action_buttons = {}
        self._download_manager_rows = {}
        self._download_manager_groups = {}
        self._download_manager_before_search = {}
        self._download_sections = {}
        self._download_manager_entries_snapshot = []
        self._download_manager_loaded = False
        self._download_manager_render_generation = 0
        self._download_manager_render_queue = []
        self._connect_theme_changed(self._restyle_download_manager_badges)
        return page

    def _download_manager_catalog(self) -> dict[str, dict]:
        catalog = {}
        characters = read_catalog(OUTFIT_JSON, "characters")
        if isinstance(characters, dict):
            for character, info in characters.items():
                key = str(character or '').strip()
                if not key:
                    continue
                details = info if isinstance(info, dict) else {}
                catalog[key] = {
                    'character': key,
                    'display': str(details.get('display') or key),
                    'catalogued': True,
                }
        for model in self._configured_models:
            character = str(model.get('character') or '').strip()
            if character:
                catalog.setdefault(character, {
                    'character': character,
                    'display': self._model_manager.get_display_name(character),
                    'catalogued': True,
                })
        return catalog

    @staticmethod
    def _download_manager_band_data() -> list[dict]:
        bands = read_catalog(BAND_JSON, "bands")
        return [band for band in bands if isinstance(band, dict)]

    def _download_manager_entries(self, sources: dict[str, dict]) -> list[dict]:
        catalog = self._download_manager_catalog()
        for character in sources:
            catalog.setdefault(character, {
                'character': character,
                'display': self._model_manager.get_display_name(character),
                'catalogued': False,
            })
        entries = []
        for character, metadata in catalog.items():
            source = sources.get(character, {'archives': [], 'folders': []})
            entries.append({
                **metadata,
                'archives': source['archives'],
                'folders': source['folders'],
                'archive_size': int(source.get('archive_size') or 0),
                'folder_size': int(source.get('folder_size') or 0),
            })
        return entries

    def _order_download_collections(self):
        # Both catalogs share a scan. Move whole sections, keeping live downloads intact.
        sections = getattr(self, "_download_sections", {})
        first = sections.get("revue" if self._revue else "bandori")
        if first is not None and self._download_manager_list_layout.indexOf(first) > 0:
            self._download_manager_list_layout.insertWidget(0, first)

    def _group_download_manager_entries(self, entries: list[dict]) -> list[tuple[str, str, list[dict]]]:
        by_character = {entry['character']: entry for entry in entries}
        grouped = []
        assigned = set()
        bands = self._download_manager_band_data()
        if getattr(self, "_revue", False):
            bands.sort(key=lambda band: not band.get("id", "").startswith("rs_school_"))
        for band in bands:
            characters = [
                by_character[character]
                for character in band.get('characters', [])
                if character in by_character
            ]
            if characters:
                section = "revue" if band.get("id", "").startswith("rs_school_") else "bandori"
                grouped.append((section, str(band.get('display') or band.get('id') or ''), characters))
                assigned.update(entry['character'] for entry in characters)
        remaining = sorted(
            (entry for entry in entries if entry['character'] not in assigned),
            key=lambda entry: entry['display'].casefold(),
        )
        if remaining:
            grouped.append((
                "custom",
                _tr('ModelManager.custom_models_band', default='自定义模型'),
                remaining,
            ))
        return grouped

    def _refresh_download_management_page(self, force: bool = False):
        if not hasattr(self, '_download_manager_list_layout'):
            return
        if getattr(self, '_download_manager_workers', {}):
            return
        if getattr(self, '_download_manager_loaded', False) and not force:
            return
        scan_worker = getattr(self, '_download_manager_scan_worker', None)
        if scan_worker is not None:
            return

        self._download_manager_refresh_btn.setEnabled(False)
        self._download_manager_library.setSummary(_tr('SettingsWindow.download_management_scanning'))
        # Keep a rescan from replacing a card while its download is still active.
        for button in self._download_manager_action_buttons.values():
            button.setEnabled(False)
        worker = DownloadManagerScanWorker(parent=self)
        self._download_manager_scan_worker = worker
        worker.finished.connect(
            lambda worker=worker: self._on_download_manager_scan_finished(worker)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_download_manager_scan_finished(self, worker):
        if worker is not getattr(self, '_download_manager_scan_worker', None):
            return
        self._download_manager_scan_worker = None
        sources = worker.sources
        if sources is None:
            self._download_manager_refresh_btn.setEnabled(True)
            for button in self._download_manager_action_buttons.values():
                button.setEnabled(True)
            self._download_manager_library.setSummary(_tr('SettingsWindow.download_management_scan_error'))
            return
        self._download_manager_loaded = True
        self._populate_download_management_page(
            self._download_manager_entries(sources)
        )

    def _download_manager_counts(self, entries):
        counts = [_tr(
            'SettingsWindow.download_management_summary',
            downloaded=sum(bool(entry['archives'] or entry['folders']) for entry in entries),
            total=len(entries),
        )]
        active = sum(entry['character'] in self._download_manager_workers for entry in entries)
        failed = sum(entry.get('failed', False) for entry in entries)
        if active:
            counts.append(_tr('SettingsWindow.download_management_filter_active') + f' {active}')
        if failed:
            counts.append(_tr('SettingsWindow.download_management_filter_failed') + f' {failed}')
        return '  ·  '.join(counts)

    def _update_download_manager_summary(self):
        entries = self._download_manager_entries_snapshot
        size = sum(e.get('archive_size', 0) + e.get('folder_size', 0) for e in entries)
        summary = self._download_manager_counts(entries)
        if size:
            summary += '  ·  ' + _format_file_size(size)
        self._download_manager_library.setSummary(summary)
        for group, members in self._download_manager_groups.values():
            group.setSummary(self._download_manager_counts(members))
        self._filter_download_manager()

    def _filter_download_manager(self, changed=None):
        query = self._download_manager_search.text().casefold().strip()
        status = self._download_manager_filter.currentData()
        show_matches = bool(query or status in ('active', 'failed'))
        for group, members in self._download_manager_groups.values():
            any_visible = False
            for entry in members:
                key = entry['character']
                row = self._download_manager_rows.get(key)
                if not row:
                    continue
                local = bool(entry['archives'] or entry['folders'])
                matches = {
                    'all': True, 'local': local, 'missing': not local,
                    'active': key in self._download_manager_workers, 'failed': entry.get('failed', False),
                }
                visible = matches[status] and query in row['search_text']
                row['card'].setVisible(visible)
                if row['divider'] is not None:
                    row['divider'].setVisible(visible and any_visible)
                any_visible |= visible
            was_hidden = group.isHidden()
            group.setVisible(any_visible)
            # Restore manual disclosure choices when the search is cleared.
            if show_matches and group not in self._download_manager_before_search:
                self._download_manager_before_search[group] = group.toggle.isChecked()
            if show_matches and any_visible and (changed is not None or was_hidden) and not group.toggle.isChecked():
                group.setExpanded(True)
            elif not show_matches and group in self._download_manager_before_search:
                expanded = self._download_manager_before_search.pop(group)
                if expanded != group.toggle.isChecked():
                    group.setExpanded(expanded)
        for section in self._download_sections.values():
            section.setVisible(any(
                not group.isHidden() and group.parentWidget() is section
                for group, _ in self._download_manager_groups.values()
            ))
        if self._download_manager_loaded and not self._download_manager_render_queue:
            message = 'empty' if not self._download_manager_entries_snapshot else 'no_results'
            self._download_manager_empty.setText(_tr('SettingsWindow.download_management_' + message))
            self._download_manager_empty.setVisible(not any(
                not group.isHidden() for group, _ in self._download_manager_groups.values()
            ))

    def _populate_download_management_page(self, entries: list[dict]):
        self._download_manager_render_generation += 1
        generation = self._download_manager_render_generation
        expanded = {
            key: self._download_manager_before_search.get(group, group.toggle.isChecked())
            for key, (group, _) in self._download_manager_groups.items()
        }
        while self._download_manager_list_layout.count():
            widget = self._download_manager_list_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._download_manager_action_buttons = {}
        self._download_manager_rows = {}
        self._download_manager_groups = {}
        self._download_manager_before_search = {}
        self._download_manager_entries_snapshot = entries
        self._download_manager_empty.hide()
        self._download_sections = {}
        icons = {'bandori': FluentIcon.MUSIC, 'revue': FluentIcon.EDUCATION, 'custom': FluentIcon.FOLDER}
        queue = self._download_manager_render_queue = []
        for section, band_name, members in self._group_download_manager_entries(entries):
            if section not in self._download_sections:
                container = QWidget(self._download_manager_list)
                layout = QVBoxLayout(container)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(12)
                self._download_sections[section] = container
                self._download_manager_list_layout.addWidget(container)
            key = (section, band_name)
            group = SettingsGroup(
                self._download_sections[section].layout(), band_name, icons[section],
                collapsible=True, expanded=expanded.get(key, not queue and not expanded),
            )
            self._download_manager_groups[key] = (group, members)
            queue.extend((group, entry) for entry in members)
        self._update_download_manager_summary()
        QTimer.singleShot(0, self._download_manager_list, lambda: self._render_download_manager_batch(generation))

    def _render_download_manager_batch(self, generation: int):
        if generation != self._download_manager_render_generation:
            return
        queue = self._download_manager_render_queue
        batch = queue[:6]
        del queue[:6]
        for group, entry in batch:
            divider = group.divider() if group.body_layout.count() else None
            card = self._create_download_manager_card(entry, group.body)
            group.body_layout.addWidget(card)
            row = self._download_manager_rows[entry['character']]
            row['divider'] = divider
            row['search_text'] = ' '.join((
                group.accessibleName(), entry['display'], entry['character'], REVUE_PACKS.get(entry['character'], ''),
            )).casefold()
        self._filter_download_manager()
        if queue:
            QTimer.singleShot(0, self._download_manager_list, lambda: self._render_download_manager_batch(generation))
        elif self._download_manager_scan_worker is None and not self._download_manager_workers:
            self._download_manager_refresh_btn.setEnabled(True)

    def _restyle_download_manager_badges(self):
        for row in getattr(self, '_download_manager_rows', {}).values():
            self._style_download_manager_badge(row['badge'], row['entry'])

    def _create_download_manager_card(self, entry: dict, parent: QWidget) -> QWidget:
        card = QWidget(parent)
        card.setObjectName('downloadManagerCard')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)

        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(4)
        title = StrongBodyLabel(card)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setText(_wrap_download_text(entry['display']))
        title.setAccessibleName(entry['display'])
        title.setWordWrap(True)
        text_column.addWidget(title)
        detail = setting_hint(self._download_manager_entry_detail(entry), card)
        detail.setObjectName('downloadManagerDetail')
        detail.setToolTip(self._download_manager_paths(entry))
        text_column.addWidget(detail)
        row.addLayout(text_column, 1)

        badge = QLabel(card)
        badge.setObjectName('downloadManagerBadge')
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setMinimumHeight(24)
        badge.setWordWrap(True)
        self._style_download_manager_badge(badge, entry)
        row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)

        action = self._download_manager_action(entry)
        button = None
        if action:
            is_update = action == 'update'
            button = PushButton(
                FluentIcon.SYNC if is_update else FluentIcon.DOWNLOAD,
                _tr(
                    'SettingsWindow.download_management_update' if is_update else 'SettingsWindow.download_management_download',
                    default='更新' if is_update else '下载',
                ),
                card,
            )
            button.setFixedHeight(34)
            button.setAccessibleName(f"{button.text()} · {entry['display']}")
            button.clicked.connect(
                lambda checked=False, item=entry:
                self._start_download_manager_package(item['character'], bool(item['archives']))
            )
            self._download_manager_action_buttons[entry['character']] = button
            row.addWidget(button)
        layout.addLayout(row)

        progress = ProgressBar(card)
        progress.setAccessibleName(entry['display'])
        progress.hide()
        layout.addWidget(progress)
        progress_label = setting_hint('', card)
        progress_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        progress_label.hide()
        layout.addWidget(progress_label)
        self._download_manager_rows[entry['character']] = {
            'entry': entry,
            'card': card,
            'detail': detail,
            'badge': badge,
            'button': button,
            'progress': progress,
            'progress_label': progress_label,
        }
        return card

    @staticmethod
    def _download_manager_paths(entry):
        return '\n'.join(str(path) for path in [*entry['archives'], *entry['folders']])

    def _download_manager_entry_detail(self, entry: dict) -> str:
        descriptions = []
        if entry['archives']:
            descriptions.append(_tr(
                'SettingsWindow.download_management_archive_detail',
                default='ZST 包 {size}',
                size=_format_file_size(entry.get('archive_size', 0)),
            ))
        if entry['folders']:
            descriptions.append(_tr(
                'SettingsWindow.download_management_folder_detail',
                default='文件夹 {size}',
                size=_format_file_size(entry.get('folder_size', 0)),
            ))
        name = REVUE_PACKS.get(entry['character'], entry['character'])
        return '  ·  '.join([_wrap_download_text(name), *descriptions])

    def _download_manager_action(self, entry: dict) -> str:
        if entry['archives']:
            return "update"
        if entry['catalogued'] and not entry['folders']:
            return 'download'
        return ''

    @staticmethod
    def _download_manager_source_label(entry: dict) -> str:
        if entry['archives'] and entry['folders']:
            return _tr('SettingsWindow.download_management_source_both', default='ZST + 文件夹')
        if entry['archives']:
            return _tr('SettingsWindow.download_management_source_zst', default='ZST 包')
        if entry['folders']:
            return _tr('SettingsWindow.download_management_source_folder', default='文件夹')
        return _tr('SettingsWindow.download_management_source_record', default='未下载')

    def _style_download_manager_badge(self, badge: QLabel, entry: dict):
        dark = isDarkTheme()
        text = self._download_manager_source_label(entry)
        if entry['character'] in self._download_manager_workers:
            text = _tr('SettingsWindow.download_management_filter_active')
            background = '#203d50' if dark else '#e0eefc'
            foreground = '#91cafa' if dark else '#075885'
        elif entry.get('failed'):
            text = _tr('SettingsWindow.download_management_filter_failed')
            background = '#50252b' if dark else '#fae6e8'
            foreground = '#ffadb1' if dark else '#a4262c'
        elif entry['archives']:
            background = '#203d50' if dark else '#e0eefc'
            foreground = '#91cafa' if dark else '#075885'
        elif entry['folders']:
            background = '#243a35' if dark else '#e5f5ef'
            foreground = '#71d4b3' if dark else '#087a5b'
        else:
            background = '#333333' if dark else '#eef0f4'
            foreground = '#b7bdc8' if dark else '#667085'
        badge.setText(text)
        badge.setStyleSheet(f'''
            QLabel#downloadManagerBadge {{
                color: {foreground};
                background: {background};
                border-radius: 8px;
                font-size: 12px;
                font-weight: 600;
                padding: 3px 8px;
            }}
        ''')

    def _start_download_manager_package(self, character: str, force: bool):
        workers = getattr(self, '_download_manager_workers', None)
        if workers is None:
            workers = self._download_manager_workers = {}
        if character in workers or getattr(self, '_download_manager_scan_worker', None) is not None:
            return
        row = self._download_manager_rows.get(character)
        if not row:
            return
        self._download_manager_refresh_btn.setEnabled(False)
        if 'entry' in row:
            row['entry'].pop('failed', None)
            row['progress_label'].setTextColor('#555c68', '#bec2cc')
        button = row.get('button')
        if button is not None:
            button.setEnabled(False)
        progress = row['progress']
        progress.setRange(0, 0)
        progress.show()
        progress_label = row['progress_label']
        progress_label.setText(_tr(
            'SettingsWindow.download_management_downloading',
            default='正在下载 {character}...',
            character=_wrap_download_text(row.get('entry', {}).get('display', character)),
        ))
        progress_label.show()

        worker = ModelPackageDownloadWorker(
            [character], MODELS_DIR, parent=self, overwrite=force,
        )
        workers[character] = worker
        if 'entry' in row:
            self._style_download_manager_badge(row['badge'], row['entry'])
            self._update_download_manager_summary()
        worker.progress.connect(self._on_download_manager_progress)
        worker.finished.connect(self._on_download_manager_finished)
        worker.error.connect(self._on_download_manager_error)
        worker.start()

    def _download_manager_character_for_worker(self, worker) -> str:
        for character, active_worker in self._download_manager_workers.items():
            if active_worker is worker:
                return character
        return ''

    def _on_download_manager_progress(self, info: dict):
        character = self._download_manager_character_for_worker(self.sender())
        if not character:
            character = str(info.get('current') or '')
        row = self._download_manager_rows.get(character)
        if not row:
            return
        total = int(info.get('total_bytes') or 0)
        downloaded = int(info.get('downloaded_bytes') or 0)
        progress = row['progress']
        # Byte counts can exceed QProgressBar's signed 32-bit limit.
        received = _format_file_size(downloaded)
        if total > 0:
            percent = min(100, downloaded * 100 // total)
            progress.setRange(0, 100)
            progress.setValue(percent)
            received = f'{percent}%  ·  {received} / {_format_file_size(total)}'
        else:
            progress.setRange(0, 0)
        speed = self._format_download_speed(float(info.get('speed') or 0.0))
        row['progress_label'].setText(f'{received}  ·  {speed}')

    def _on_download_manager_finished(self, result: dict):
        character = self._download_manager_character_for_worker(self.sender())
        if not character:
            return
        failed = result.get('failed', []) or []
        self._finish_download_manager_operation(character)
        all_finished = not self._download_manager_workers
        if failed:
            self._show_download_manager_error(character, '; '.join(failed[:3]))
            if all_finished:
                self._rescan_download_manager_models()
            InfoBar.error(
                _tr('SettingsWindow.download_management_failed_title', default='模型包下载失败'),
                '; '.join(failed[:3]),
                duration=6000,
                position=InfoBarPosition.TOP,
                parent=self,
            )
            return
        self._mark_download_manager_card_complete(character)
        if all_finished:
            self._rescan_download_manager_models()
        InfoBar.success(
            _tr('SettingsWindow.download_management_done_title', default='模型包已更新'),
            _tr(
                'SettingsWindow.download_management_done_content',
                default='{character} 已下载完成。',
                character=self._download_manager_rows[character]['entry']['display'],
            ),
            duration=3000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _on_download_manager_error(self, message: str):
        character = self._download_manager_character_for_worker(self.sender())
        if not character:
            return
        self._finish_download_manager_operation(character)
        self._show_download_manager_error(character, message)
        if not self._download_manager_workers:
            self._rescan_download_manager_models()
        InfoBar.error(
            _tr('SettingsWindow.download_management_failed_title', default='模型包下载失败'),
            message,
            duration=6000,
            position=InfoBarPosition.TOP,
            parent=self,
        )

    def _finish_download_manager_operation(self, character: str):
        worker = self._download_manager_workers.pop(character, None)
        if worker is not None:
            worker.deleteLater()
        row = self._download_manager_rows.get(character)
        if row:
            row['progress'].setRange(0, 100)
            row['progress'].hide()
            row['progress_label'].hide()
            button = row.get('button')
            if button is not None:
                button.setEnabled(True)
        if not self._download_manager_workers:
            self._download_manager_refresh_btn.setEnabled(True)

    def _show_download_manager_error(self, character: str, message: str):
        row = self._download_manager_rows.get(character)
        if not row:
            return
        row['entry']['failed'] = True
        self._style_download_manager_badge(row['badge'], row['entry'])
        row['progress_label'].setTextColor('#a4262c', '#ff9999')
        row['progress_label'].setText(_wrap_download_text(message))
        row['progress_label'].show()
        self._update_download_manager_summary()

    def _mark_download_manager_card_complete(self, character: str):
        row = self._download_manager_rows.get(character)
        if not row:
            return
        entry = row['entry']
        entry.pop('failed', None)
        archive = model_package_path(MODELS_DIR, character)
        entry['archives'] = [archive] if archive.exists() else entry['archives']
        if archive.exists():
            try:
                entry['archive_size'] = archive.stat().st_size
            except OSError:
                pass
        entry['catalogued'] = True
        self._update_download_manager_summary()
        row['detail'].setText(self._download_manager_entry_detail(entry))
        row['detail'].setToolTip(self._download_manager_paths(entry))
        self._style_download_manager_badge(row['badge'], entry)
        button = row.get('button')
        if button is not None:
            button.setText(_tr('SettingsWindow.download_management_update', default='更新'))
            button.setIcon(FluentIcon.SYNC)
            button.setAccessibleName(f"{button.text()} · {entry['display']}")

    def _rescan_download_manager_models(self):
        self._model_manager = ModelManager()
        self._invalidate_model_resources()
        self._update_wizard_model_status()
        self._update_wizard_footer()
