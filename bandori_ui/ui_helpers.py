import os

from PySide6.QtCore import Qt, QRectF, QTimer, QEvent
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPixmap, QKeySequence, QRegion
from PySide6.QtWidgets import QApplication, QTextEdit, QFrame
from qfluentwidgets import Action, FluentIcon, RoundMenu, isDarkTheme

from bandori_core.app_theme import accent_color
from bandori_core.i18n_manager import tr as _tr
from bandori_platform.win32_dwm import apply_windows_11_border_fix, frame_changed


AVATAR_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}


class FluentContextTextEdit(QTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.viewport().installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj == self.viewport() and event.type() == QEvent.Type.ContextMenu:
            self._show_context_menu(event.globalPos())
            event.accept()
            return True
        return super().eventFilter(obj, event)

    def contextMenuEvent(self, event):
        self._show_context_menu(event.globalPos())
        event.accept()

    def _show_context_menu(self, pos):
        menu = RoundMenu(parent=self)
        self._style_context_menu(menu)
        cursor = self.textCursor()
        has_selection = cursor.hasSelection()
        has_text = bool(self.toPlainText())
        can_edit = not self.isReadOnly()

        undo_action = self._make_context_action(
            menu, FluentIcon.RETURN, _tr("Common.undo", default="Undo"), QKeySequence.StandardKey.Undo, self.undo
        )
        redo_action = self._make_context_action(
            menu, FluentIcon.ROTATE, _tr("Common.redo", default="Redo"), QKeySequence.StandardKey.Redo, self.redo
        )
        undo_action.setEnabled(can_edit and self.document().isUndoAvailable())
        redo_action.setEnabled(can_edit and self.document().isRedoAvailable())
        menu.addActions([undo_action, redo_action])
        menu.addSeparator()

        cut_action = self._make_context_action(
            menu, FluentIcon.CUT, _tr("Common.cut", default="Cut"), QKeySequence.StandardKey.Cut, self.cut
        )
        copy_action = self._make_context_action(
            menu, FluentIcon.COPY, _tr("Common.copy", default="Copy"), QKeySequence.StandardKey.Copy, self.copy
        )
        paste_action = self._make_context_action(
            menu, FluentIcon.PASTE, _tr("Common.paste", default="Paste"), QKeySequence.StandardKey.Paste, self.paste
        )
        delete_action = self._make_context_action(
            menu, FluentIcon.DELETE, _tr("Common.delete", default="Delete"), None, self._delete_selection
        )
        cut_action.setEnabled(can_edit and has_selection)
        copy_action.setEnabled(has_selection)
        paste_action.setEnabled(can_edit and self.canInsertFromMimeData(QApplication.clipboard().mimeData()))
        delete_action.setEnabled(can_edit and has_selection)
        menu.addActions([cut_action, copy_action, paste_action, delete_action])
        menu.addSeparator()

        select_all_action = self._make_context_action(
            menu,
            FluentIcon.CLEAR_SELECTION,
            _tr("Common.select_all", default="Select All"),
            QKeySequence.StandardKey.SelectAll,
            self.selectAll,
        )
        select_all_action.setEnabled(has_text)
        menu.addAction(select_all_action)
        menu.exec(pos, ani=True)

    def _make_context_action(self, menu, icon, text, shortcut, slot):
        action = Action(icon, text, menu)
        if shortcut is not None:
            action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(slot)
        return action

    def _style_context_menu(self, menu):
        dark = isDarkTheme()
        bg = "#1f2430" if dark else "#ffffff"
        text = "#f4f6fb" if dark else "#20242d"
        muted = "rgba(255, 255, 255, 138)" if dark else "rgba(32, 36, 45, 150)"
        border = "rgba(255, 255, 255, 24)" if dark else "rgba(32, 36, 45, 28)"
        hover = "rgba(255, 255, 255, 20)" if dark else "rgba(160, 32, 96, 18)"
        pressed = "rgba(255, 255, 255, 30)" if dark else "rgba(160, 32, 96, 30)"
        accent = accent_color(dark)

        menu.setObjectName("FluentTextEditContextMenu")
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        menu.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        menu.setAutoFillBackground(True)
        menu.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        menu.view.setViewportMargins(0, 6, 0, 6)
        menu.view.setObjectName("FluentTextEditContextMenuView")
        menu.view.setFrameShape(QFrame.Shape.NoFrame)
        menu.view.setGraphicsEffect(None)
        menu.view.setAutoFillBackground(True)
        menu.view.viewport().setAutoFillBackground(True)
        menu.view.viewport().setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

        palette = menu.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(bg))
        palette.setColor(QPalette.ColorRole.Base, QColor(bg))
        palette.setColor(QPalette.ColorRole.Text, QColor(text))
        menu.setPalette(palette)
        menu.view.setPalette(palette)

        menu_style = f"""
            QMenu#FluentTextEditContextMenu,
            RoundMenu#FluentTextEditContextMenu {{
                background: {bg};
                border: none;
                border-radius: 12px;
            }}
            QListWidget#FluentTextEditContextMenuView,
            MenuActionListWidget#FluentTextEditContextMenuView {{
                background: {bg};
                color: {text};
                border: 1px solid {border};
                border-radius: 12px;
                outline: none;
                padding: 4px;
                selection-background-color: transparent;
            }}
            QListWidget#FluentTextEditContextMenuView::item,
            MenuActionListWidget#FluentTextEditContextMenuView::item {{
                height: 32px;
                border: none;
                border-radius: 7px;
                color: {text};
                padding: 0 12px 0 10px;
                margin: 1px 4px;
            }}
            QListWidget#FluentTextEditContextMenuView::item:selected,
            QListWidget#FluentTextEditContextMenuView::item:hover,
            MenuActionListWidget#FluentTextEditContextMenuView::item:selected,
            MenuActionListWidget#FluentTextEditContextMenuView::item:hover {{
                background: {hover};
                color: {text};
            }}
            QListWidget#FluentTextEditContextMenuView::item:pressed,
            MenuActionListWidget#FluentTextEditContextMenuView::item:pressed {{
                background: {pressed};
            }}
            QListWidget#FluentTextEditContextMenuView::item:disabled,
            MenuActionListWidget#FluentTextEditContextMenuView::item:disabled {{
                color: {muted};
            }}
            QListWidget#FluentTextEditContextMenuView::separator,
            MenuActionListWidget#FluentTextEditContextMenuView::separator {{
                height: 1px;
                background: {border};
                margin: 5px 8px;
            }}
            QListWidget#FluentTextEditContextMenuView QScrollBar:vertical,
            MenuActionListWidget#FluentTextEditContextMenuView QScrollBar:vertical {{
                width: 6px;
                background: transparent;
            }}
            QListWidget#FluentTextEditContextMenuView QScrollBar::handle:vertical,
            MenuActionListWidget#FluentTextEditContextMenuView QScrollBar::handle:vertical {{
                background: {accent};
                border-radius: 3px;
            }}
        """
        menu.setStyleSheet(menu_style)
        menu.view.setStyleSheet(menu_style)
        menu.view.viewport().setStyleSheet(f"background: {bg}; border: none; color: {text};")
        menu.aboutToShow.connect(lambda: QTimer.singleShot(0, lambda: self._refresh_context_menu_window(menu)))

    def _refresh_context_menu_window(self, menu):
        width = menu.width()
        height = menu.height()
        if width > 0 and height > 0:
            path = QPainterPath()
            path.addRoundedRect(QRectF(0, 0, width, height), 12, 12)
            menu.setMask(QRegion(path.toFillPolygon().toPolygon()))

        hwnd = int(menu.winId())
        if hwnd:
            apply_windows_11_border_fix(hwnd)
            frame_changed(hwnd)

    def _delete_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.removeSelectedText()
            self.setTextCursor(cursor)


def circular_pixmap(source: QPixmap, size: int) -> QPixmap:
    if source.isNull():
        return QPixmap()

    scaled = source.scaled(
        size,
        size,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    rounded = QPixmap(size, size)
    rounded.fill(Qt.GlobalColor.transparent)
    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path_shape = QPainterPath()
    path_shape.addEllipse(QRectF(0, 0, size, size))
    painter.setClipPath(path_shape)
    painter.drawPixmap(0, 0, scaled)
    painter.end()
    return rounded


def rounded_avatar_pixmap(path: str, size: int) -> QPixmap:
    if not path or not os.path.exists(path):
        return QPixmap()
    source = QPixmap(path)
    if source.isNull():
        return QPixmap()

    side = min(source.width(), source.height())
    crop = source.copy(
        max(0, (source.width() - side) // 2),
        max(0, (source.height() - side) // 2),
        side,
        side,
    )
    return circular_pixmap(crop, size)
