"""Shared Fluent layout for the desktop pet's settings forms."""

from PySide6.QtCore import QEvent, QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractButton, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget,
)

from settings_window.constants import (
    BodyLabel, ComboBox, FluentIcon, LineEdit, Slider, SpinBox, StrongBodyLabel, SwitchButton, TitleLabel,
    _tr, isDarkTheme,
)
from settings_window.motion import RevealPanel
from settings_window.widgets import OpaqueDropDownComboBox, connect_theme_changed_weak
from qfluentwidgets import IconWidget


def relative_luminance(color: QColor) -> float:
    def linear(component):
        return component / 12.92 if component <= 0.04045 else ((component + 0.055) / 1.055) ** 2.4

    return (0.2126 * linear(color.redF()) + 0.7152 * linear(color.greenF())
            + 0.0722 * linear(color.blueF()))


def swatch_ink(color: QColor) -> str:
    """Choose the higher-contrast foreground for a color swatch or initial."""
    return "#000000" if relative_luminance(color) > 0.179 else "#ffffff"


def setting_hint(text: str, parent: QWidget) -> BodyLabel:
    label = BodyLabel(parent)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.pixelFontSize = 13
    label.setTextColor("#555c68", "#bec2cc")
    return label


class AdaptiveRow(QWidget):
    """Stack tools or fields when their shared row gets too narrow."""

    def __init__(self, parent, breakpoint, spacing=8):
        super().__init__(parent)
        self._breakpoint = breakpoint
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(spacing)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        direction = QHBoxLayout.Direction
        target = direction.TopToBottom if self.width() < self._breakpoint else direction.LeftToRight
        if self.row.direction() == target:
            return
        self.row.setDirection(target)
        # A reveal measures synchronously. Invalidate any intermediate list's
        # cached size hint now, before its queued layout request is delivered.
        widget = self
        while widget is not None and not isinstance(widget, (RevealPanel, SettingsGroup)):
            widget.updateGeometry()
            widget = widget.parentWidget()


def page_layout(page, title, subtitle, *, accent, name="SettingsPage", header_action=None):
    page.setProperty("sectionAccent", accent)
    # Let the scroll area use heightForWidth throughout the reveal. A static
    # minimum based on wrapped labels would change the range again at the end.
    page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 6)
    layout.setSpacing(12)
    layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    heading = QVBoxLayout()
    heading.setSpacing(4)
    label = TitleLabel(title, page)
    label.setWordWrap(True)
    label.setObjectName(name + "Title")
    if header_action is None:
        heading.addWidget(label)
    else:
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(label, 1)
        row.addWidget(header_action, 0, Qt.AlignmentFlag.AlignVCenter)
        heading.addLayout(row)
    if subtitle:
        description = setting_hint(subtitle, page)
        description.setObjectName(name + "Subtitle")
        description.pixelFontSize = 14
        heading.addWidget(description)
    layout.addLayout(heading)
    return layout


class SettingsComboBox(OpaqueDropDownComboBox):
    """The bundled Fluent combo normally opens only on mouse release."""

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space, Qt.Key.Key_F4):
            if not event.isAutoRepeat():
                self._toggleComboMenu()
        elif key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            step = 1 if key == Qt.Key.Key_Down else -1
            index = self.currentIndex() + step
            while 0 <= index < self.count():
                if self.items[index].isEnabled:
                    self._onItemClicked(index)
                    break
                index += step
        else:
            return super().keyPressEvent(event)
        event.accept()


class SettingsNameComboBox(SettingsComboBox):
    """Keep profile, character and preset names readable when the pane shrinks."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(36)

    def add_choice(self, name, key):
        # The Fluent popup resolves clicks by label. Keep names that coincide
        # (including after truncation) separately selectable by their IDs.
        base = self.fontMetrics().elidedText(name.strip(), Qt.TextElideMode.ElideRight, 360)
        label = base
        number = 1
        while self.findText(label) >= 0:
            number += 1
            label = f"{base} ({number})"
        self.addItem(label, userData=key)

    def setText(self, text):
        short = self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(0, self.width() - 48))
        self.setToolTip(text if short != text else "")
        super().setText(short.replace("&", "&&"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.currentText())


class _Rule(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(1)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor(255, 255, 255, 19) if isDarkTheme() else QColor(0, 0, 0, 21))


class _Chevron(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self.angle = 0

    def setProgress(self, progress):
        self.angle = 90 * progress
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.translate(8, 8)
            painter.rotate(self.angle)
            FluentIcon.CHEVRON_RIGHT_MED.render(painter, QRectF(-7, -7, 14, 14))


class _Expander(QAbstractButton):
    """Make the full header a keyboard-accessible target, including its summary."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self._keyboard_focus = False

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() != Qt.FocusReason.MouseFocusReason
        super().focusInEvent(event)

    def mousePressEvent(self, event):
        self._keyboard_focus = False
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        self._keyboard_focus = True
        if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            self.click()
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        focus = self.hasFocus() and self._keyboard_focus
        if not focus and not self.underMouse():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            ink = QColor("#e4e4e4" if isDarkTheme() else "#303030")
            painter.setPen(QPen(ink, 2) if focus else Qt.PenStyle.NoPen)
            if self.underMouse():
                painter.setBrush(QColor(255, 255, 255, 12) if isDarkTheme() else QColor(0, 0, 0, 9))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 6, 6)


def _label_control(control, title, hint):
    control.setAccessibleName(title)
    if hint:
        control.setAccessibleDescription(hint)
    if isinstance(control, (LineEdit, SpinBox)):
        control.setCustomFocusedBorderColor("#54595f", "#c2c6cb")
    if isinstance(control, SwitchButton):
        control.setOnText(_tr("ChatCommand.state_on"))
        control.setOffText(_tr("ChatCommand.state_off"))
        control.hBox.insertWidget(0, control.label)
        control.setSpacing(9)
        control.setTextColor("#555c68", "#bec2cc")
        control.indicator.setAccessibleName(title)
        control.indicator.setAccessibleDescription(hint)
        control.indicator.setFocusPolicy(Qt.FocusPolicy.StrongFocus)


class _RowTitle(BodyLabel):
    """Reflect keyboard focus and disabled state, including custom-painted controls."""

    def __init__(self, title, parent, control):
        super().__init__(parent)
        self.setText(title)
        # Keep QLabel's height-for-width policy so the grid reserves wrapped lines.
        self.setWordWrap(True)
        target = control.indicator if isinstance(control, SwitchButton) else control
        target.installEventFilter(self)
        if not target.isEnabled():
            self._sync_enabled(target)

    def _sync_enabled(self, target):
        enabled = target.isEnabled()
        self.setTextColor("#000000" if enabled else "#666c76", "#ffffff" if enabled else "#a7abb3")
        if isinstance(target, Slider):
            # QFluentWidgets paints the active groove even when input is disabled.
            color = QColor() if enabled else QColor("#898989")
            target.setThemeColor(color, color)
            target.handle.update()
            target.update()

    def eventFilter(self, target, event):
        if event.type() == QEvent.Type.EnabledChange:
            self._sync_enabled(target)
        elif event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            keyboard_focus = event.type() == QEvent.Type.FocusIn and event.reason() in (
                Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
            )
            font = self.font()
            if font.underline() != keyboard_focus:
                font.setUnderline(keyboard_focus)
                self.setFont(font)
        return False


class SettingsGroup(QWidget):
    """A group of related settings. Collapsing it preserves the draft controls."""

    def __init__(self, layout, title, icon, *, collapsible=False, expanded=False, summary="", header_action=None):
        super().__init__(layout.parentWidget())
        layout.addWidget(self, 0, Qt.AlignmentFlag.AlignTop)
        self.setAccessibleName(title)
        # Dynamic lists can have several containers between a group and its page.
        ancestor = self.parentWidget()
        while ancestor is not None and not ancestor.property("sectionAccent"):
            ancestor = ancestor.parentWidget()
        self._accent = QColor(ancestor.property("sectionAccent")) if ancestor else self.palette().highlight().color()
        self._icon = icon
        column = QVBoxLayout(self)
        column.setContentsMargins(1, 1, 1, 1)
        column.setSpacing(0)
        self.toggle = _Expander(self) if collapsible else None
        header = self.toggle or QWidget(self)
        header.setAccessibleName(title)
        column.addWidget(header)
        row = QHBoxLayout(header)
        row.setContentsMargins(16, 12, 16, 12)
        row.setSpacing(12)
        self._symbol = IconWidget(header)
        self._symbol.setFixedSize(20, 20)
        self._update_icon()
        connect_theme_changed_weak(self, "_update_icon")
        row.addWidget(self._symbol)
        labels = QVBoxLayout()
        labels.setSpacing(2)
        caption = self.caption = StrongBodyLabel(header)
        caption.setTextFormat(Qt.TextFormat.PlainText)
        caption.setText(title)
        caption.setWordWrap(True)
        caption.pixelFontSize = 16
        labels.addWidget(caption)
        self.summary = setting_hint("", header)
        labels.addWidget(self.summary)
        self.setSummary(summary)
        row.addLayout(labels, 1)
        if header_action is not None:
            # Clicking the switch label must not also toggle the expander.
            header_action.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
            row.addWidget(header_action, 0, Qt.AlignmentFlag.AlignVCenter)
        self._panel = RevealPanel(self.toggle) if self.toggle else QWidget(self)
        self.body = self._panel.body if self.toggle else self._panel
        column.addWidget(self._panel)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(16, 14, 16, 14)
        self.body_layout.setSpacing(12)
        if self.toggle:
            self._arrow = _Chevron(header)
            row.addWidget(self._arrow)
            self._panel.progressChanged.connect(self._arrow.setProgress)
            self.toggle.toggled.connect(self.setExpanded)
            self.setExpanded(expanded)

    def _update_icon(self):
        color = self._accent.lighter(135) if isDarkTheme() else self._accent.darker(115)
        self._symbol.setIcon(self._icon.icon(color=color))

    def setAccent(self, color):
        self._accent = QColor(color)
        self._update_icon()

    def setSummary(self, text):
        self.summary.setText(text)
        self.summary.setVisible(bool(text))
        if self.toggle:
            self.toggle.setAccessibleDescription(text)

    def setExpanded(self, expanded):
        if not self.toggle:
            return
        if self.toggle.isChecked() != expanded:
            self.toggle.setChecked(expanded)
            return
        self._panel.setExpanded(expanded)

    def paintEvent(self, event):
        dark = isDarkTheme()
        border = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 27)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor(255, 255, 255, 11) if dark else QColor(0, 0, 0, 6))
            painter.setPen(border)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 9, 9)
            if not self._panel.isHidden():
                y = self._panel.y() - .5
                painter.drawLine(QLineF(1, y, self.width() - 1, y))

    def divider(self):
        rule = _Rule(self.body)
        self.body_layout.addWidget(rule)
        return rule

    def _row(self, title, control, hint, *, slider=False):
        if self.body_layout.count():
            self.divider()
        row = QGridLayout()
        row.setHorizontalSpacing(14)
        row.setVerticalSpacing(3)
        row.setColumnStretch(0, 2)
        row.setColumnStretch(1, 3 if slider else 0)
        row.addWidget(_RowTitle(title, self.body, control), 0, 0)
        description = setting_hint(hint, self.body) if hint else None
        if description:
            row.addWidget(description, 1, 0)
        _label_control(control, title, hint)
        if isinstance(control, ComboBox):
            control.setMinimumWidth(max(control.minimumWidth(), 156))
        row.addWidget(control, 0, 1, -1, 1)
        self.body_layout.addLayout(row)
        return row, description

    def add_row(self, title, control, hint=""):
        return self._row(title, control, hint)[1]

    def add_slider(self, title, slider, value_widget, hint=""):
        row, description = self._row(title, slider, hint, slider=True)
        if isinstance(value_widget, QLabel):
            value_widget.setMinimumWidth(76)
            value_widget.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        else:
            _label_control(value_widget, title, hint)
        row.addWidget(value_widget, 0, 2, -1, 1)
        return description

    def add_field(self, title, control, hint="", *, action=None):
        field = QVBoxLayout()
        field.setSpacing(5)
        label = BodyLabel(title, self.body)
        label.setWordWrap(True)
        field.addWidget(label)
        _label_control(control, title, hint)
        inputs = QHBoxLayout()
        inputs.setSpacing(8)
        inputs.addWidget(control, 1)
        if action:
            inputs.addWidget(action)
        field.addLayout(inputs)
        self.body_layout.addLayout(field)
        if hint:
            description = setting_hint(hint, self.body)
            field.addWidget(description)
            return description
