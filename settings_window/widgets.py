import sys
import tempfile
import weakref
import warnings
from pathlib import Path

from PySide6.QtCore import QProcess
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QToolButton

from settings_window.constants import *
from settings_window.images import read_scaled_image
from settings_window.motion import InteractionAnimation, RevealPanel, can_animate


class PortraitLabel(QLabel):
    """Paint the decoded portrait directly, without QLabel's icon-size cache."""

    def __init__(self, parent):
        super().__init__(parent)
        self._portrait = QPixmap()

    def setPixmap(self, portrait):
        self._portrait = QPixmap(portrait)
        super().setPixmap(portrait)
        self.update()

    def clear(self):
        self._portrait = QPixmap()
        super().clear()

    def setText(self, text):
        self._portrait = QPixmap()
        super().setText(text)

    def paintEvent(self, event):
        portrait = self._portrait
        if portrait.isNull():
            super().paintEvent(event)
            return
        size = portrait.deviceIndependentSize()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            target = QRectF(0, 0, size.width(), size.height())
            target.moveCenter(QRectF(self.rect()).center())
            painter.drawPixmap(target, portrait, QRectF(portrait.rect()))


class _DisclosureButton(QToolButton):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.click()
        else:
            super().keyPressEvent(event)


class DisclosureSection(QWidget):
    """Keep infrequent controls constructed, but out of the everyday reading path."""

    def __init__(self, title, parent=None, *, expanded=False):
        super().__init__(parent)
        self.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.toggle = _DisclosureButton(self)
        self.toggle.setObjectName("disclosureToggle")
        self.toggle.setText(title)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setCheckable(True)
        self.toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.addWidget(self.toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.summary = _wrap_label(BodyLabel(self))
        self.summary.setObjectName("disclosureSummary")
        self.summary.setMinimumWidth(0)
        self.summary.hide()
        layout.addWidget(self.summary)
        self._panel = RevealPanel(self.toggle)
        self.body = self._panel.body
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(4, 0, 4, 4)
        self.body_layout.setSpacing(12)
        layout.addWidget(self._panel)
        self.toggle.toggled.connect(self.setExpanded)
        self.setExpanded(expanded)

    def setExpanded(self, expanded):
        if self.toggle.isChecked() != bool(expanded):
            self.toggle.setChecked(bool(expanded))
            return
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self._panel.setExpanded(bool(expanded))

    def setSummary(self, text):
        self.summary.setText(text)
        self.summary.setVisible(bool(text))
        self.toggle.setAccessibleDescription(text)


class PageRefreshTimer(QTimer):
    """Refresh a page only while its window is visible and not minimized."""

    def __init__(self, page: QWidget, interval_ms: int, refresh):
        super().__init__(page)
        self._page = page
        self._window = None
        self._refresh_interval = interval_ms
        self._refresh = refresh
        self.setInterval(interval_ms)
        self.timeout.connect(self._refresh_visible_page)
        page.installEventFilter(self)
        self._sync_visibility()

    def _sync_visibility(self):
        window = self._page.window()
        if window is not self._window:
            if self._window is not None and self._window is not self._page:
                self._window.removeEventFilter(self)
            self._window = window
            if window is not self._page:
                window.installEventFilter(self)
        if self._page.isVisible() and not window.isMinimized():
            if not self.isActive():
                # Defer the first refresh until page construction/show has finished.
                self.start(0)
        else:
            self.stop()

    def _refresh_visible_page(self):
        if not self._page.isVisible() or self._page.window().isMinimized():
            self.stop()
            return
        self.setInterval(self._refresh_interval)
        self._refresh()

    def eventFilter(self, watched, event):
        event_type = event.type()
        if event_type == QEvent.Type.Hide:
            self.stop()
        elif event_type in (QEvent.Type.Show, QEvent.Type.WindowStateChange,
                            QEvent.Type.ParentChange):
            self._sync_visibility()
        return super().eventFilter(watched, event)


def connect_theme_changed_weak(widget, method_name: str):
    widget_ref = weakref.ref(widget)
    connection = None

    def disconnect():
        nonlocal connection
        if connection is None:
            return
        current_connection = connection
        connection = None
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                qconfig.themeChanged.disconnect(current_connection)
            except (RuntimeError, TypeError):
                try:
                    qconfig.themeChanged.disconnect(invoke)
                except (RuntimeError, TypeError):
                    pass

    def invoke():
        obj = widget_ref()
        if obj is None or not isValid(obj):
            disconnect()
            return
        method = getattr(obj, method_name, None)
        if callable(method):
            method()

    connection = qconfig.themeChanged.connect(invoke)
    widget.destroyed.connect(lambda *_: disconnect())
    return connection


class _PreviewProcess(QProcess):
    """Own the disposable frame directory until the last child has exited."""

    def __init__(self):
        super().__init__(QApplication.instance())
        self.directory = tempfile.TemporaryDirectory(prefix="bandori-preview-")
        self._retiring = False
        self.started.connect(self._retire_if_requested)
        self.finished.connect(self._retire_if_requested)
        self.errorOccurred.connect(self._retire_if_requested)

    def retire(self):
        self._retiring = True
        self._retire_if_requested()

    def _retire_if_requested(self):
        if not self._retiring:
            return
        if self.state() == QProcess.ProcessState.NotRunning:
            self._retiring = False
            self.directory.cleanup()
            self.deleteLater()
        elif self.state() == QProcess.ProcessState.Running:
            self.kill()


class Live2DPreviewRenderWidget(QLabel):
    """Display an asynchronously rendered Neocari frame without a GL context."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._process = _PreviewProcess()
        self._directory = self._process.directory
        self.destroyed.connect(self._process.retire)
        self._process.started.connect(self._cancel_superseded)
        self._process.finished.connect(self._finished)
        self._process.errorOccurred.connect(self._failed)
        self._model_path = ""
        self._quality = "balanced"
        self._pixmap = None
        self._serial = 0
        self._active_serial = 0
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(80, 100)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.setInterval(20000)
        self._timeout.timeout.connect(self._process.kill)

    def _cancel_superseded(self):
        if self._active_serial != self._serial:
            self._process.kill()

    def set_render_quality(self, profile):
        quality = normalize_live2d_quality(profile)
        if quality != self._quality:
            self._quality = quality
            if self._model_path:
                self.set_model_path(self._model_path)

    def set_clear_color(self, r, g, b, a):
        self.setStyleSheet(f"background-color: rgb({int(r*255)}, {int(g*255)}, {int(b*255)});")

    def set_model_path(self, path):
        self._serial += 1
        self._model_path = path
        self._pixmap = None
        self.clear()
        self.setToolTip("")
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.kill()
            return  # finished() starts the latest pending request.
        self._start()

    def _start(self):
        from bandori_core.native_pet import native_executable
        from bandori_core.process_utils import app_base_dir, app_data_dir
        if not self._model_path:
            return
        self._active_serial = self._serial
        self._output = str(Path(self._directory.name) / f"frame-{self._serial}.png")
        try:
            program = str(native_executable(app_base_dir()))
        except OSError as exc:
            self.setText(str(exc))
            return
        self._process.setProgram(program)
        self._process.setArguments([
            "--render-preview", self._model_path,
            "--output", self._output,
            "--root", str(app_data_dir()),
            "--quality", self._quality,
        ])
        self._timeout.start()
        self._process.start()

    def _finished(self, code, status):
        self._timeout.stop()
        output = Path(self._output)
        superseded = self._active_serial != self._serial
        try:
            if not superseded:
                image = QPixmap(str(output)) if code == 0 else QPixmap()
                if image.isNull():
                    self._failed()
                else:
                    self._pixmap = image
                    self._rescale()
        finally:
            if output.parent == Path(self._directory.name):
                output.unlink(missing_ok=True)
        if superseded:
            self._start()

    def _failed(self, error=None):
        self._timeout.stop()
        if self._active_serial != self._serial:
            if error == QProcess.ProcessError.FailedToStart:
                self._start()
            return
        if error is not None and error != QProcess.ProcessError.FailedToStart:
            return  # finished() will consume the stderr and retire the frame.
        self.setText(_tr("SettingsWindow.preview_failed_title"))
        details = bytes(self._process.readAllStandardError()).decode("utf-8", errors="replace")
        self.setToolTip(details or self._process.errorString())

    def _rescale(self):
        if self._pixmap is not None:
            self.setPixmap(self._pixmap.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def render_once(self):
        self._rescale()

    def dispose(self):
        self._timeout.stop()
        self._model_path = ""
        self._serial += 1
        self._process.kill()


class FluentContextLineEdit(QLineEdit):
    def contextMenuEvent(self, event):
        menu = LineEditMenu(self)
        menu.exec(event.globalPos(), ani=True)


class FluentPlainTextEdit(QPlainTextEdit):
    def insertFromMimeData(self, source):
        self.insertPlainText(source.text())


class CodeLineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self):
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event):
        self._editor.line_number_area_paint_event(event)


class JsonCodeEdit(FluentPlainTextEdit):
    INDENT = "  "

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("JsonCodeEdit")
        self._line_number_area = CodeLineNumberArea(self)
        self.blockCountChanged.connect(self.update_line_number_area_width)
        self.updateRequest.connect(self.update_line_number_area)
        self.cursorPositionChanged.connect(self._update_editor_caret)
        self.update_line_number_area_width(0)
        font = QFont("Cascadia Mono")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        font.setPointSize(10)
        self.setFont(font)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * len(self.INDENT))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setAcceptDrops(True)

    def line_number_area_width(self) -> int:
        digits = len(str(max(1, self.blockCount())))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_editor_caret(self):
        self.viewport().update()
        self._line_number_area.update()

    def update_line_number_area_width(self, _block_count):
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def update_line_number_area(self, rect, dy):
        if dy:
            self._line_number_area.scroll(0, dy)
        else:
            self._line_number_area.update(0, rect.y(), self._line_number_area.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self.update_line_number_area_width(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._line_number_area.setGeometry(QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height()))

    def line_number_area_paint_event(self, event):
        painter = QPainter(self._line_number_area)
        dark = isDarkTheme()
        painter.fillRect(event.rect(), QColor("#252525" if dark else "#f4f4f4"))
        painter.setPen(QColor("#8f8f8f" if dark else "#737373"))

        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = int(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + int(self.blockBoundingRect(block).height())
        current_block = self.textCursor().blockNumber()
        width = self._line_number_area.width() - 5

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                if block_number == current_block:
                    painter.setPen(QColor(BANDORI_PRIMARY_DARK if dark else BANDORI_PRIMARY))
                else:
                    painter.setPen(QColor("#8f8f8f" if dark else "#737373"))
                painter.drawText(0, top, width, self.fontMetrics().height(), Qt.AlignmentFlag.AlignRight, str(block_number + 1))
            block = block.next()
            top = bottom
            if block.isValid():
                bottom = top + int(self.blockBoundingRect(block).height())
            block_number += 1

    def keyPressEvent(self, event):
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_Tab and not (
            modifiers
            & (
                Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.AltModifier
                | Qt.KeyboardModifier.ShiftModifier
            )
        ):
            self._indent_selection()
            return
        if key == Qt.Key.Key_Backtab or (
            key == Qt.Key.Key_Tab and modifiers & Qt.KeyboardModifier.ShiftModifier
        ):
            self._unindent_selection()
            return
        super().keyPressEvent(event)

    def _selected_blocks(self):
        cursor = self.textCursor()
        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        if end > start:
            end -= 1
        block = self.document().findBlock(start)
        last = self.document().findBlock(end)
        blocks = []
        while block.isValid():
            blocks.append(block)
            if block == last:
                break
            block = block.next()
        return blocks

    def _indent_selection(self):
        cursor = self.textCursor()
        if not cursor.hasSelection():
            cursor.insertText(self.INDENT)
            return
        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        blocks = self._selected_blocks()
        cursor.beginEditBlock()
        for block in blocks:
            line_cursor = QTextCursor(block)
            line_cursor.insertText(self.INDENT)
        cursor.endEditBlock()
        cursor.setPosition(start)
        cursor.setPosition(end + len(self.INDENT) * len(blocks), QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)

    def _unindent_selection(self):
        cursor = self.textCursor()
        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        blocks = self._selected_blocks()
        removed_before_start = 0
        removed_total = 0
        cursor.beginEditBlock()
        for block in blocks:
            text = block.text()
            count = 0
            if text.startswith("\t"):
                count = 1
            else:
                count = min(len(text) - len(text.lstrip(" ")), len(self.INDENT))
            if count <= 0:
                continue
            if block.position() < start:
                removed_before_start += count
            removed_total += count
            line_cursor = QTextCursor(block)
            line_cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, count)
            line_cursor.removeSelectedText()
        cursor.endEditBlock()
        if cursor.hasSelection():
            new_start = max(0, start - removed_before_start)
            new_end = max(new_start, end - removed_total)
            cursor.setPosition(new_start)
            cursor.setPosition(new_end, QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)


class OpaqueDropDownComboBox(ComboBox):
    def _createComboMenu(self):
        return OpaqueDropDownComboBoxMenu(self)

    def _showComboMenu(self):
        if not self.items:
            return

        menu = self._createComboMenu()
        for item in self.items:
            action = QAction(item.icon, item.text)
            action.setEnabled(item.isEnabled)
            menu.addAction(action)

        menu.view.itemClicked.connect(lambda i: self._onItemClicked(self.findText(i.text().lstrip())))

        if menu.view.width() < self.width():
            menu.view.setMinimumWidth(self.width())
            menu.adjustSize()

        menu.setMaxVisibleItems(self.maxVisibleItems())
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.closedSignal.connect(self._onDropMenuClosed)
        self.dropMenu = menu

        if self.currentIndex() >= 0 and self.items:
            menu.setDefaultAction(menu.actions()[self.currentIndex()])

        x = -menu.width() // 2 + menu.layout().contentsMargins().left() + self.width() // 2
        pd = self.mapToGlobal(QPoint(x, self.height()))
        hd = menu.view.heightForAnimation(pd, MenuAnimationType.FADE_IN_DROP_DOWN)

        # The fade-in pull-up animation anchors the menu 15 px below `pos`.
        # Move the anchor above the combo so the popup does not overlap the
        # closed combo and cover the last visible option when it flips upward.
        pu = self.mapToGlobal(QPoint(x, -15))
        hu = menu.view.heightForAnimation(pu, MenuAnimationType.FADE_IN_PULL_UP)

        if hd >= hu:
            menu.view.adjustSize(pd, MenuAnimationType.FADE_IN_DROP_DOWN)
            menu.exec(pd, aniType=MenuAnimationType.FADE_IN_DROP_DOWN)
        else:
            menu.view.adjustSize(pu, MenuAnimationType.FADE_IN_PULL_UP)
            menu.exec(pu, aniType=MenuAnimationType.FADE_IN_PULL_UP)


class OpaqueDropDownComboBoxMenu(ComboBoxMenu):
    _RADIUS = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        dark = isDarkTheme()
        bg = "#2b2b2b" if dark else "#ffffff"
        border = "#4a4a4a" if dark else "#d8d8d8"
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAutoFillBackground(True)
        self.setGraphicsEffect(None)
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(bg))
        palette.setColor(QPalette.ColorRole.Base, QColor(bg))
        self.setPalette(palette)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.view.setAutoFillBackground(True)
        self.view.viewport().setAutoFillBackground(True)
        self.view.viewport().setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.view.viewport().setStyleSheet(f"background: {bg};")
        self.view.setGraphicsEffect(None)
        self.setStyleSheet(
            self.styleSheet()
            + f"""
            OpaqueDropDownComboBoxMenu, RoundMenu {{
                background: {bg};
                border: none;
                border-radius: {self._RADIUS}px;
            }}
            """
        )
        self.view.setStyleSheet(
            self.view.styleSheet()
            + f"""
            MenuActionListWidget#comboListWidget {{
                background: {bg};
                border: 1px solid {border};
                border-radius: {self._RADIUS}px;
            }}
            """
        )

    def _rounded_region(self, rect):
        rect = QRectF(rect)
        if rect.isEmpty():
            return QRegion()
        path = QPainterPath()
        path.addRoundedRect(rect, self._RADIUS, self._RADIUS)
        return QRegion(path.toFillPolygon().toPolygon())

    def _apply_rounded_mask(self):
        region = self._rounded_region(self.rect())
        view_region = self._rounded_region(self.view.rect())
        if region.isEmpty() or view_region.isEmpty():
            return
        self.setMask(region)
        self.view.setMask(view_region)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_rounded_mask()

    def exec(self, pos, ani=True, aniType=MenuAnimationType.DROP_DOWN):
        if aniType == MenuAnimationType.DROP_DOWN:
            aniType = MenuAnimationType.FADE_IN_DROP_DOWN
        elif aniType == MenuAnimationType.PULL_UP:
            aniType = MenuAnimationType.FADE_IN_PULL_UP
        self.view.adjustSize(pos, aniType)
        self.adjustSize()
        self._apply_rounded_mask()
        if not ani:
            aniType = MenuAnimationType.NONE
        self.aniManager = MenuAnimationManager.make(self, aniType)
        self.aniManager.exec(pos)
        self.show()
        if getattr(self, "isSubMenu", False) and getattr(self, "menuItem", None):
            self.menuItem.setSelected(True)


class ModelListItem(QWidget):
    selected = Signal(str)
    remove_requested = Signal(str)

    def __init__(self, character: str, title: str, subtitle: str, current: bool, parent=None):
        super().__init__(parent)
        self._character = character
        self._current = current
        self._interaction = InteractionAnimation(self, current)
        self.setObjectName("ModelListItem")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 6, 6)
        layout.setSpacing(6)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        self._title = BodyLabel(title, self)
        self._subtitle = QLabel(subtitle, self)
        for label in (self._title, self._subtitle):
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            label.setToolTip(label.text())
        text_col.addWidget(self._title)
        text_col.addWidget(self._subtitle)
        layout.addLayout(text_col, 1)

        self._remove_btn = QToolButton(self)
        self._remove_btn.setText("x")
        self._remove_btn.setFixedSize(22, 22)
        self._remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._remove_btn.clicked.connect(lambda: self.remove_requested.emit(self._character))
        layout.addWidget(self._remove_btn, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.setFixedHeight(50)
        self._apply_theme()
        connect_theme_changed_weak(self, "_apply_theme")

    def set_current(self, current: bool, animate: bool = False):
        if self._current != current:
            self._current = current
            self._interaction.set_selected(current, animate)

    def paintEvent(self, event):
        levels = self._interaction.levels
        if levels.isNull():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setOpacity(levels.y())
            painter.setBrush(self._selected_bg)
            painter.drawRoundedRect(self.rect(), 8, 8)
            painter.setOpacity(levels.x())
            painter.setBrush(self._hover_bg)
            painter.drawRoundedRect(self.rect(), 8, 8)
            if levels.y():
                painter.setOpacity(levels.y())
                painter.setBrush(self._marker)
                height = 24 * levels.y()
                painter.drawRoundedRect(QRectF(0, (self.height() - height) / 2, 3, height), 1.5, 1.5)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self._character)
        super().mousePressEvent(event)

    def _apply_theme(self):
        dark = isDarkTheme()
        self._selected_bg = QColor(BANDORI_PRIMARY_SOFT_DARK if dark else BANDORI_PRIMARY_SOFT)
        self._hover_bg = QColor(BANDORI_PRIMARY_SOFT_DARK_HOVER if dark else BANDORI_PRIMARY_SOFT_HOVER)
        self._marker = QColor(accent_color(dark))
        if self.parentWidget() and self.parentWidget().property("revue"):
            self._selected_bg = QColor("#43405a" if dark else "#ffeed5")
            self._hover_bg = QColor("#364468" if dark else "#d7e1ff")
            self._marker = QColor("#ffbd57" if dark else "#b52739")
        text = "#f7f7fb" if dark else "#1f2328"
        muted = "#9aa5bd" if dark else "#657089"
        danger = "#ff6b6b" if dark else "#c42b1c"
        self.setStyleSheet(f"""
            QLabel {{ color: {muted}; font-size: 11px; }}
            BodyLabel {{ color: {text}; font-size: 13px; }}
            QToolButton {{
                color: {danger};
                background: transparent;
                border: none;
                border-radius: 11px;
                font-weight: 700;
            }}
            QToolButton:hover {{ background: {'#4a2730' if dark else '#fde7e9'}; }}
        """)


class AddModelListItem(QPushButton):
    add_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(_tr("SettingsWindow.model_list_add"), parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(38)
        self.clicked.connect(self.add_requested.emit)
        self._apply_theme()
        connect_theme_changed_weak(self, "_apply_theme")

    def _apply_theme(self):
        dark = isDarkTheme()
        border = accent_color(dark)
        bg = "#242226" if dark else BANDORI_PRIMARY_SOFT
        hover = "#30262b" if dark else BANDORI_PRIMARY_SOFT_HOVER
        text = BANDORI_PRIMARY_DARK if dark else BANDORI_PRIMARY
        if self.parentWidget() and self.parentWidget().property("revue"):
            text = border = "#ffbd57" if dark else "#b52739"
            bg = "#202740" if dark else "#edf1ff"
            hover = "#364468" if dark else "#d7e1ff"
        self.setStyleSheet(f"""
            QPushButton {{
                color: {text};
                background: {bg};
                border: 1px dashed {border};
                border-radius: 10px;
                font-weight: 600;
                text-align: center;
            }}
            QPushButton:hover {{ background: {hover}; }}
        """)


class RoleplayStatusDot(QWidget):
    def __init__(self, status: str, parent=None):
        super().__init__(parent)
        self._status = status if status in _ROLEPLAY_STATUS_COLORS else "red"
        self.setFixedSize(14, 14)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setToolTip(_tr(_ROLEPLAY_STATUS_TIPS.get(self._status, "")))

    def paintEvent(self, event):
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(255, 255, 255, 210), 2))
        painter.setBrush(QBrush(QColor(_ROLEPLAY_STATUS_COLORS[self._status])))
        painter.drawEllipse(1, 1, self.width() - 2, self.height() - 2)


class FullHitToolButton(QToolButton):
    def hitButton(self, pos):
        return self.rect().contains(pos)


class FavoriteButton(FullHitToolButton):
    """Pulse the painted heart without resizing the button or changing layout."""

    def __init__(self, parent):
        super().__init__(parent)
        self._pulse = None
        self.setCheckable(True)
        self.clicked.connect(self._play_pulse)

    def _play_pulse(self, checked):
        if not can_animate(self):
            return
        if self._pulse is None:
            self._pulse = QVariantAnimation(self)
            self._pulse.setDuration(200)
            self._pulse.setStartValue(0)
            self._pulse.setEndValue(0)
            self._pulse.valueChanged.connect(self.update)
        self._pulse.stop()
        self._pulse.setKeyValueAt(0.35, 5 if checked else -4)
        self._pulse.start()

    def initStyleOption(self, option):
        super().initStyleOption(option)
        if self._pulse is not None:
            delta = self._pulse.currentValue()
            option.iconSize += QSize(delta, delta)

    def hideEvent(self, event):
        if self._pulse is not None:
            self._pulse.setCurrentTime(self._pulse.duration())
        super().hideEvent(event)


class CharacterCard(CardWidget):
    char_selected = Signal(str)
    favorite_toggled = Signal(str, bool)
    delete_requested = Signal(str)

    def __init__(self, char_key: str, display_name: str, costume_count: int,
                 image_path: str = "", roleplay_status: str = "red", parent=None,
                 image_data: bytes = b"", favorite: bool = False, deletable: bool = False):
        super().__init__(parent)
        self._char_key = char_key
        self._favorite = bool(favorite)
        self._disabled_for_existing = False
        self.setFixedSize(220, 360)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._status_dot = RoleplayStatusDot(roleplay_status, self)
        self._favorite_btn = FavoriteButton(self)
        self._favorite_btn.setChecked(self._favorite)
        self._favorite_btn.setFixedSize(28, 28)
        self._favorite_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._favorite_btn.setToolTip(_tr("SettingsWindow.favorite_character_tooltip"))
        self._favorite_btn.clicked.connect(self._on_favorite_clicked)
        self._favorite_btn.raise_()

        self._delete_btn = None
        if deletable:
            self._delete_btn = FullHitToolButton(self)
            self._delete_btn.setFixedSize(28, 28)
            self._delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._delete_btn.setToolTip(_tr("SettingsWindow.custom_model_delete_tooltip"))
            self._delete_btn.clicked.connect(self._on_delete_clicked)
            self._delete_btn.raise_()

        self._position_status_dot()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        dpr = self.devicePixelRatioF()
        image = QPixmap.fromImage(read_scaled_image(
            image_path, image_data, QSize(round(188 * dpr), round(260 * dpr)),
        ))
        image.setDevicePixelRatio(dpr)
        if not image.isNull():
            image_label = QLabel(self)
            image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            image_label.setPixmap(image)
            layout.addWidget(image_label, 1)

        name_label = StrongBodyLabel(display_name, self)
        name_label.setWordWrap(True)
        layout.addWidget(name_label)

        self._count_label = BodyLabel(_tr("costume_count", count=costume_count), self)
        self._count_label.setStyleSheet(self._count_label_style())
        layout.addWidget(self._count_label)

        layout.addStretch()
        self.clicked.connect(self._on_card_clicked)
        connect_theme_changed_weak(self, "_update_count_label_style")
        connect_theme_changed_weak(self, "_update_favorite_style")
        self._update_favorite_style()

    @staticmethod
    def _count_label_style():
        return f"color: {'#999999' if isDarkTheme() else '#888888'};"

    def _update_count_label_style(self):
        self._count_label.setStyleSheet(self._count_label_style())

    def _on_card_clicked(self):
        if self._disabled_for_existing:
            return
        self.char_selected.emit(self._char_key)

    def _on_favorite_clicked(self, checked: bool):
        self._favorite = bool(checked)
        self._update_favorite_style()
        self.favorite_toggled.emit(self._char_key, self._favorite)

    def _on_delete_clicked(self):
        self.delete_requested.emit(self._char_key)

    def set_favorite(self, favorite: bool):
        self._favorite = bool(favorite)
        self._favorite_btn.setChecked(self._favorite)
        self._update_favorite_style()

    def _update_favorite_style(self):
        dark = isDarkTheme()
        icon_color = accent_color(dark) if self._favorite else ("#9aa5bd" if dark else "#7b8494")
        bg = BANDORI_PRIMARY_SOFT_DARK if self._favorite and dark else BANDORI_PRIMARY_SOFT if self._favorite else "#2b2b2b" if dark else "#ffffff"
        hover = BANDORI_PRIMARY_SOFT_DARK_HOVER if dark else BANDORI_PRIMARY_SOFT_HOVER
        border = accent_color(dark) if self._favorite else "#4a4a4a" if dark else "#d9dde7"
        self._favorite_btn.setIcon(FluentIcon.HEART.icon(color=QColor(icon_color)))
        self._favorite_btn.setStyleSheet(f"""
            QToolButton {{
                background: {bg};
                border: 1px solid {border};
                border-radius: 14px;
            }}
            QToolButton:hover {{
                background: {hover};
                border-color: {accent_color(dark)};
            }}
        """)
        if self._delete_btn is not None:
            self._delete_btn.setIcon(FluentIcon.DELETE.icon(color=QColor("#e74c3c")))
            self._delete_btn.setStyleSheet(f"""
                QToolButton {{
                    background: {'#2b2b2b' if dark else '#ffffff'};
                    border: 1px solid {'#4a4a4a' if dark else '#d9dde7'};
                    border-radius: 14px;
                }}
                QToolButton:hover {{
                    background: rgba(231, 76, 60, 0.16);
                    border-color: #e74c3c;
                }}
            """)

    def set_disabled_for_existing(self, disabled: bool):
        self._disabled_for_existing = disabled
        self.setCursor(Qt.CursorShape.ForbiddenCursor if disabled else Qt.CursorShape.PointingHandCursor)
        self._favorite_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setGraphicsEffect(None)
        if disabled:
            effect = QGraphicsOpacityEffect(self)
            effect.setOpacity(0.38)
            self.setGraphicsEffect(effect)
            self._favorite_btn.raise_()
            if self._delete_btn is not None:
                self._delete_btn.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_status_dot()

    def _position_status_dot(self):
        self._status_dot.move(self.width() - self._status_dot.width() - 12, 12)
        self._favorite_btn.move(self.width() - self._favorite_btn.width() - 8, 34)
        self._favorite_btn.raise_()
        if self._delete_btn is not None:
            self._delete_btn.move(self.width() - self._delete_btn.width() - 8, 66)
            self._delete_btn.raise_()


class BandCard(CardWidget):
    band_selected = Signal(str)

    def __init__(self, band_id: str, display_name: str, character_count: int,
                 logo_path: str = "", roleplay_status: str = "red", parent=None):
        super().__init__(parent)
        self._band_id = band_id
        self.setFixedSize(180, 146 if band_id.startswith("rs_school_") else 120)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._status_dot = RoleplayStatusDot(roleplay_status, self)
        self._position_status_dot()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        name_label = StrongBodyLabel(display_name, self)
        name_label.setWordWrap(True)
        name_label.setContentsMargins(0, 0, 16, 0)
        layout.addWidget(name_label)

        self._count_label = BodyLabel(_tr("character_count", count=character_count), self)
        self._count_label.setStyleSheet(self._count_label_style())
        layout.addWidget(self._count_label)

        logo = QPixmap(logo_path) if logo_path else QPixmap()
        if not logo.isNull():
            logo_label = QLabel(self)
            logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            logo_label.setPixmap(
                logo.scaled(
                    142, 36,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            layout.addWidget(logo_label)

        layout.addStretch()
        self.clicked.connect(self._on_card_clicked)
        connect_theme_changed_weak(self, "_update_count_label_style")

    @staticmethod
    def _count_label_style():
        return f"color: {'#999999' if isDarkTheme() else '#888888'};"

    def _update_count_label_style(self):
        self._count_label.setStyleSheet(self._count_label_style())

    def _on_card_clicked(self):
        self.band_selected.emit(self._band_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_status_dot()

    def _position_status_dot(self):
        self._status_dot.move(self.width() - self._status_dot.width() - 12, 12)


class CostumeItem(QPushButton):
    preview_requested = Signal(object, str)
    preview_toggled = Signal(object, str)
    preview_cancelled = Signal(str)
    favorite_toggled = Signal(str, bool)

    def __init__(self, costume_id: str, display_name: str, parent=None, favorite: bool = False,
                 model_format: str = ""):
        super().__init__(parent)
        self._costume_id = costume_id
        self._display_name = display_name
        self._favorite = bool(favorite)
        self._is_moc3 = str(model_format or "").lower() == "moc3"
        self._has_format_badge = str(model_format or "").lower() in {"moc3", "vrm"}
        self.setText(display_name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(40)
        self.setCheckable(True)
        self._format_badge = QLabel("VRM" if str(model_format).lower() == "vrm" else "MOC3", self)
        self._format_badge.setObjectName("Moc3Badge")
        self._format_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._format_badge.setFixedSize(44, 20)
        self._format_badge.setVisible(self._is_moc3 or str(model_format).lower() == "vrm")
        self._preview_btn = FullHitToolButton(self)
        self._preview_btn.setIcon(FluentIcon.VIEW.icon())
        self._preview_btn.setToolTip(_tr("SettingsWindow.preview_costume_tooltip"))
        self._preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._preview_btn.setFixedSize(28, 28)
        self._preview_btn.clicked.connect(lambda checked=False: self.preview_toggled.emit(self, self._costume_id))
        self._favorite_btn = FavoriteButton(self)
        self._favorite_btn.setChecked(self._favorite)
        self._favorite_btn.setToolTip(_tr("SettingsWindow.favorite_costume_tooltip"))
        self._favorite_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._favorite_btn.setFixedSize(28, 28)
        self._favorite_btn.clicked.connect(self._on_favorite_clicked)
        self._format_badge.raise_()
        self._preview_btn.raise_()
        self._favorite_btn.raise_()
        self._update_stylesheet()
        connect_theme_changed_weak(self, "_update_stylesheet")

    def _update_stylesheet(self):
        dark = isDarkTheme()
        bg = "#2d2d2d" if dark else "#fafafa"
        border = "#555555" if dark else "#e0e0e0"
        hover_bg = BANDORI_PRIMARY_SOFT_DARK_HOVER if dark else BANDORI_PRIMARY_SOFT_HOVER
        hover_border = accent_color(dark)
        checked_bg = accent_color(dark)
        checked_fg = "#1a1a1a" if dark else "white"
        text_color = "#e0e0e0" if dark else "#333333"
        tool_bg = "#262626" if dark else "#ffffff"
        tool_border = "#4a4a4a" if dark else "#d9dde7"
        tool_hover = BANDORI_PRIMARY_SOFT_DARK_HOVER if dark else BANDORI_PRIMARY_SOFT_HOVER
        favorite_icon = accent_color(dark) if self._favorite else ("#9aa5bd" if dark else "#7b8494")
        self._preview_btn.setIcon(FluentIcon.VIEW.icon(color=QColor(text_color)))
        self._favorite_btn.setIcon(FluentIcon.HEART.icon(color=QColor(favorite_icon)))
        right_padding = 136 if self._has_format_badge else 84
        self.setStyleSheet(f"""
            QPushButton {{
                text-align: left;
                padding: 8px {right_padding}px 8px 16px;
                border: 1px solid {border};
                border-radius: 6px;
                background: {bg};
                font-size: 14px;
                color: {text_color};
            }}
            QPushButton:hover {{
                background: {hover_bg};
                border-color: {hover_border};
            }}
            QPushButton:checked {{
                background: {checked_bg};
                color: {checked_fg};
                border-color: {hover_border};
            }}
            QToolButton {{
                background: {tool_bg};
                border: 1px solid {tool_border};
                border-radius: 14px;
            }}
            QToolButton:hover {{
                background: {tool_hover};
                border-color: {hover_border};
            }}
            QLabel#Moc3Badge {{
                color: white;
                background: {accent_color(dark)};
                border-radius: 10px;
                font-size: 10px;
                font-weight: 700;
            }}
        """)

    @property
    def costume_id(self):
        return self._costume_id

    @property
    def display_name(self):
        return self._display_name

    def _on_favorite_clicked(self, checked: bool):
        self._favorite = bool(checked)
        self._update_stylesheet()
        self.favorite_toggled.emit(self._costume_id, self._favorite)

    def enterEvent(self, event):
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.preview_requested.emit(self, self._costume_id)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.preview_cancelled.emit(self._costume_id)
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Shift:
            self.preview_requested.emit(self, self._costume_id)
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        y = (self.height() - self._preview_btn.height()) // 2
        self._favorite_btn.move(self.width() - self._favorite_btn.width() - 10, y)
        self._preview_btn.move(self._favorite_btn.x() - self._preview_btn.width() - 8, y)
        if self._has_format_badge:
            badge_y = (self.height() - self._format_badge.height()) // 2
            self._format_badge.move(self._preview_btn.x() - self._format_badge.width() - 8, badge_y)
            self._format_badge.raise_()
        self._preview_btn.raise_()
        self._favorite_btn.raise_()


class Live2DPreviewBubble(QWidget):
    def __init__(self, quality_profile="balanced", parent=None):
        super().__init__(None)

        self._current_model_path = ""
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.resize(300, 360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 10, 10, 10)
        self._live2d_widget = Live2DPreviewRenderWidget(self)
        self._live2d_widget.set_render_quality(quality_profile)
        self._apply_live2d_background()
        layout.addWidget(self._live2d_widget)
        connect_theme_changed_weak(self, "_on_theme_changed")

    def _apply_windows_frame_fix(self):
        if os.name != "nt":
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        apply_windows_11_border_fix(hwnd)
        frame_changed(hwnd)

    def _on_theme_changed(self):
        self._apply_live2d_background()
        self.update()

    def _apply_live2d_background(self):
        if isDarkTheme():
            self._live2d_widget.set_clear_color(32 / 255, 32 / 255, 32 / 255, 1.0)
        else:
            self._live2d_widget.set_clear_color(1.0, 1.0, 1.0, 1.0)

    def set_render_quality(self, profile: str):
        self._live2d_widget.set_render_quality(profile)

    def _bubble_path(self) -> QPainterPath:
        rect = self.rect().adjusted(18, 2, -2, -2)
        tail_y = max(70, min(self.height() - 70, 150))

        path = QPainterPath()
        path.addRoundedRect(rect, 18, 18)
        tail = QPainterPath()
        tail.moveTo(19, tail_y - 18)
        tail.lineTo(2, tail_y)
        tail.lineTo(19, tail_y + 18)
        tail.closeSubpath()
        return path.united(tail)

    def _update_window_mask(self):
        self.setMask(QRegion(self._bubble_path().toFillPolygon().toPolygon()))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        dark = isDarkTheme()
        bg = QColor(32, 32, 32, 255) if dark else QColor(255, 255, 255, 255)
        border = QColor(BANDORI_PRIMARY_DARK if dark else BANDORI_PRIMARY)
        border.setAlpha(190 if dark else 165)
        shadow = QColor(0, 0, 0, 65) if dark else QColor(0, 0, 0, 38)

        path = self._bubble_path()

        shadow_path = QPainterPath(path)
        shadow_path.translate(0, 3)
        painter.fillPath(shadow_path, QBrush(shadow))
        painter.fillPath(path, QBrush(bg))
        painter.setPen(QPen(border, 1))
        painter.drawPath(path)

    def show_preview(self, model_path: str, anchor: QWidget):
        if not model_path:
            self.hide()
            return
        if model_path != self._current_model_path:
            self._current_model_path = model_path
            self._live2d_widget.set_model_path(model_path)

        top_right = anchor.mapToGlobal(anchor.rect().topRight())
        pos = top_right + QPoint(14, -120)
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            x = min(max(pos.x(), geo.left()), geo.right() - self.width())
            y = min(max(pos.y(), geo.top()), geo.bottom() - self.height())
            pos = QPoint(x, y)
        self.move(pos)
        self._update_window_mask()
        self._apply_windows_frame_fix()
        if not self.isVisible():
            self.show()
            self._apply_windows_frame_fix()
        self.raise_()
        self._live2d_widget.render_once()
        QTimer.singleShot(0, self._live2d_widget.render_once)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_window_mask()

    def is_showing(self, model_path: str) -> bool:
        return self.isVisible() and model_path == self._current_model_path


class NavButton(QPushButton):
    nav_activated = Signal(str)

    def __init__(self, nav_key: str, icon, text: str, parent=None, accent: str = BANDORI_PRIMARY):
        super().__init__(parent)
        self._nav_key = nav_key
        self._custom_icon = icon if isinstance(icon, str) else ""
        self._fluent_icon = icon if hasattr(icon, "icon") else None
        self._fallback_icon = icon if isinstance(icon, QIcon) else QIcon()
        self._accent = QColor(accent if QColor(accent).isValid() else BANDORI_PRIMARY)
        self._interaction = InteractionAnimation(self)
        self.toggled.connect(self._interaction.set_selected)
        self._icon_cache = {}
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(46)
        self.setText(text)
        self.setCheckable(True)
        self.setIconSize(QSize(18, 18))
        self._update_stylesheet()
        connect_theme_changed_weak(self, "_update_stylesheet")
        self.clicked.connect(lambda: self.nav_activated.emit(self._nav_key))

    def _update_stylesheet(self):
        self.setStyleSheet("QPushButton { border: none; background: transparent; }")
        self.update()

    def paintEvent(self, event):
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        dark = isDarkTheme()
        checked = self.isChecked()
        accent = QColor(self._accent)
        if dark:
            accent = accent.lighter(118)

        if dark:
            bg = QColor("#242226")
            hover_bg = QColor("#2f2930")
            checked_bg = self._mix_color(QColor("#242226"), accent, 0.24)
            border = QColor("#413841")
            checked_border = self._mix_color(QColor("#413841"), accent, 0.55)
            text = QColor("#f1edf2")
            checked_text = QColor("#ffffff")
            muted_text = QColor("#cfc6d0")
        else:
            bg = QColor("#ffffff")
            hover_bg = QColor("#fff6f9")
            checked_bg = QColor(accent)
            checked_bg.setAlpha(28)
            border = QColor("#ece5ea")
            checked_border = QColor(accent)
            checked_border.setAlpha(170)
            text = QColor("#242832")
            checked_text = QColor(accent)
            muted_text = QColor("#4f5968")

        hover = self._interaction.levels.x()
        selection = self._interaction.levels.y()
        rect = QRectF(self.rect()).adjusted(2, 1, -2, -1)
        painter.setPen(QPen(self._mix_color(border, checked_border, selection), 1))
        painter.setBrush(self._mix_color(self._mix_color(bg, hover_bg, hover), checked_bg, selection))
        painter.drawRoundedRect(rect, 9, 9)

        painter.save()
        painter.translate(26, self.height() / 2 - 2 * hover)
        scale = 0.90 if self.isDown() else 1 + 0.08 * hover + 0.32 * selection * (1 - selection)
        painter.scale(scale, scale)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        plate = QColor(accent)
        base_alpha = 52 if dark else 38
        plate.setAlpha(round(base_alpha + (236 - base_alpha) * selection))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(plate)
        painter.drawRoundedRect(QRectF(-14, -14, 28, 28), 8, 8)

        highlighted = selection >= 0.5
        icon_color = QColor("#ffffff") if highlighted else accent
        icon_rect = QRect(-9, -9, 18, 18)
        if self._custom_icon == "avatar":
            self._paint_avatar_icon(painter, QRectF(icon_rect), icon_color)
        elif self._fluent_icon is not None:
            # FluentIcon.icon() reads and recolors the SVG. Rasterize once per
            # state, including the screen scale and active collection color.
            dpr = self.devicePixelRatioF()
            key = (icon_color.rgba(), dpr, dark)
            cached = self._icon_cache.get(highlighted)
            if cached is None or cached[0] != key:
                pixmap = self._fluent_icon.icon(color=icon_color).pixmap(QSize(18, 18), dpr)
                self._icon_cache[highlighted] = (key, pixmap)
            painter.drawPixmap(icon_rect, self._icon_cache[highlighted][1])
        else:
            self._fallback_icon.paint(painter, icon_rect)
        painter.restore()

        font = QFont(self.font())
        font.setPointSize(10)
        font.setWeight(QFont.Weight.DemiBold if checked else QFont.Weight.Medium)
        painter.setFont(font)
        painter.setPen(self._mix_color(self._mix_color(text, muted_text, hover), checked_text, selection))
        text_rect = QRect(50, 0, max(1, self.width() - 58), self.height())
        label = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)

    @staticmethod
    def _mix_color(base: QColor, overlay: QColor, amount: float) -> QColor:
        amount = max(0.0, min(1.0, amount))
        inv = 1.0 - amount
        return QColor(
            int(base.red() * inv + overlay.red() * amount),
            int(base.green() * inv + overlay.green() * amount),
            int(base.blue() * inv + overlay.blue() * amount),
            int(base.alpha() * inv + overlay.alpha() * amount),
        )

    @staticmethod
    def _paint_avatar_icon(painter: QPainter, rect: QRectF, color: QColor):
        painter.save()
        pen = QPen(color, max(2, int(round(rect.width() * 0.12))))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        head_size = rect.width() * 0.38
        head = QRectF(
            rect.center().x() - head_size / 2,
            rect.top() + rect.height() * 0.13,
            head_size,
            head_size,
        )
        painter.drawEllipse(head)

        shoulders = QPainterPath()
        shoulders.moveTo(rect.left() + rect.width() * 0.18, rect.bottom() - rect.height() * 0.12)
        shoulders.cubicTo(
            rect.left() + rect.width() * 0.26,
            rect.top() + rect.height() * 0.62,
            rect.left() + rect.width() * 0.38,
            rect.top() + rect.height() * 0.57,
            rect.center().x(),
            rect.top() + rect.height() * 0.57,
        )
        shoulders.cubicTo(
            rect.left() + rect.width() * 0.62,
            rect.top() + rect.height() * 0.57,
            rect.left() + rect.width() * 0.74,
            rect.top() + rect.height() * 0.62,
            rect.right() - rect.width() * 0.18,
            rect.bottom() - rect.height() * 0.12,
        )
        painter.drawPath(shoulders)
        painter.restore()


class CustomModelImportDialog(MessageBoxBase):
    """Collects a source (folder/zip), display name and costume id for an import."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.source_path = ""
        self.source_kind = ""  # "folder" | "zip"

        self.titleLabel = SubtitleLabel(_tr("SettingsWindow.custom_model_import_title"), self)
        self.viewLayout.addWidget(self.titleLabel)

        hint = BodyLabel(_tr("SettingsWindow.custom_model_import_hint"), self)
        hint.setWordWrap(True)
        self.viewLayout.addWidget(hint)

        source_row = QHBoxLayout()
        source_row.setSpacing(8)
        self._folder_btn = PushButton(FluentIcon.FOLDER_ADD, _tr("SettingsWindow.custom_model_choose_folder"), self)
        self._folder_btn.clicked.connect(self._choose_folder)
        self._zip_btn = PushButton(FluentIcon.ZIP_FOLDER, _tr("SettingsWindow.custom_model_choose_zip"), self)
        self._zip_btn.clicked.connect(self._choose_zip)
        source_row.addWidget(self._folder_btn)
        source_row.addWidget(self._zip_btn)
        self._vrm_btn = PushButton("VRM (.vrm)", self)
        self._vrm_btn.clicked.connect(self._choose_vrm)
        source_row.addWidget(self._vrm_btn)
        source_row.addStretch()
        self.viewLayout.addLayout(source_row)

        self._source_label = BodyLabel(_tr("SettingsWindow.custom_model_no_source"), self)
        self._source_label.setWordWrap(True)
        self._source_label.setStyleSheet(f"color: {'#a7b0bf' if isDarkTheme() else '#687385'};")
        self.viewLayout.addWidget(self._source_label)

        self.viewLayout.addWidget(StrongBodyLabel(_tr("SettingsWindow.custom_model_name_label"), self))
        self._name_edit = LineEdit(self)
        self._name_edit.setClearButtonEnabled(True)
        self._name_edit.setPlaceholderText(_tr("SettingsWindow.custom_model_name_placeholder"))
        self._name_edit.textChanged.connect(lambda _t: self._error_label.clear())
        self.viewLayout.addWidget(self._name_edit)

        self.viewLayout.addWidget(StrongBodyLabel(_tr("SettingsWindow.custom_model_costume_label"), self))
        self._costume_edit = LineEdit(self)
        self._costume_edit.setClearButtonEnabled(True)
        self._costume_edit.setPlaceholderText(_tr("SettingsWindow.custom_model_costume_placeholder"))
        self.viewLayout.addWidget(self._costume_edit)

        self._error_label = BodyLabel("", self)
        self._error_label.setWordWrap(True)
        self._error_label.setStyleSheet("color: #e74c3c;")
        self.viewLayout.addWidget(self._error_label)

        self.yesButton.setText(_tr("SettingsWindow.custom_model_import_confirm"))
        self.cancelButton.setText(_tr("SettingsWindow.custom_model_import_cancel"))
        self.widget.setMinimumWidth(480)

    def _choose_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, _tr("SettingsWindow.custom_model_choose_folder")
        )
        if path:
            self._set_source(path, "folder")

    def _choose_zip(self):
        path, _ = QFileDialog.getOpenFileName(
            self, _tr("SettingsWindow.custom_model_choose_zip"), "",
            _tr("SettingsWindow.custom_model_zip_filter"),
        )
        if path:
            self._set_source(path, "zip")

    def _set_source(self, path: str, kind: str):
        self.source_path = path
        self.source_kind = kind
        self._source_label.setText(path)
        self._source_label.setStyleSheet(f"color: {'#d5dae5' if isDarkTheme() else '#4b5565'};")
        self._error_label.clear()
        if not self._name_edit.text().strip():
            from pathlib import Path
            stem = Path(path).stem if kind in {"zip", "vrm"} else Path(path).name
            self._name_edit.setText(stem)

    def _choose_vrm(self):
        path, _ = QFileDialog.getOpenFileName(self, "VRM 0.x / 1.0", "", "VRM (*.vrm)")
        if path:
            self._set_source(path, "vrm")

    @property
    def display_name(self) -> str:
        return self._name_edit.text().strip()

    @property
    def costume_id(self) -> str:
        return self._costume_edit.text().strip()

    def set_error(self, message: str):
        self._error_label.setText(message)
