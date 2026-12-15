"""Short, local animations for the settings window."""

from itertools import islice

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QPropertyAnimation, QTimer, QVariantAnimation
from PySide6.QtWidgets import QGraphicsOpacityEffect, QStyle, QWidget
from shiboken6 import isValid


def can_animate(widget: QWidget) -> bool:
    return (
        widget.isVisible()
        and not widget.window().isMinimized()
        and widget.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, widget) > 0
        and not widget.visibleRegion().isEmpty()
    )


class InteractionAnimation(QVariantAnimation):
    """Use one clock for hover (x) and selection (y), even when reversing."""

    def __init__(self, widget, selected=False):
        super().__init__(widget)
        self.levels = QPointF(0, int(selected))
        self._target = QPointF(self.levels)
        self.setDuration(160)
        self.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.valueChanged.connect(self._advance)
        widget.installEventFilter(self)

    def _advance(self, levels):
        self.levels = levels
        self.parent().update()

    def set_selected(self, selected, animate=True):
        self._move_to(QPointF(self._target.x(), int(selected)), animate)

    def _move_to(self, target, animate=True):
        self.stop()
        self._target = target
        if not animate or target == self.levels or not can_animate(self.parent()):
            self._advance(target)
            return
        self.setStartValue(self.levels)
        self.setEndValue(target)
        self.start()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.Leave):
            self._move_to(QPointF(int(kind == QEvent.Type.Enter), self._target.y()))
        elif kind == QEvent.Type.Hide:
            self._move_to(QPointF(0, self._target.y()), False)
        return False


class _FadeIn(QPropertyAnimation):
    def __init__(self, widget, delay):
        effect = QGraphicsOpacityEffect(widget)
        super().__init__(effect, b"opacity", widget)
        widget.setGraphicsEffect(effect)
        widget.installEventFilter(self)
        self.setDuration(180 + delay)
        self.setStartValue(0.25)
        if delay:
            self.setKeyValueAt(delay / self.duration(), 0.25)
        self.setEndValue(1.0)
        self.finished.connect(self._clear)
        self.start()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Hide:
            self._clear()
        return False

    def _clear(self):
        self.stop()
        widget = self.parent()
        widget.removeEventFilter(self)
        if widget.graphicsEffect() is self.targetObject():
            widget.setGraphicsEffect(None)
        self.deleteLater()


def fade_in(widget, delay=0):
    if widget is not None and isValid(widget) and widget.graphicsEffect() is None and can_animate(widget):
        _FadeIn(widget, delay)


def stagger_in(widgets):
    # Wait for layout before checking the viewport. Bound both the queue and
    # the number of temporary effects independently of the result count.
    first = list(islice(widgets, 9))
    if not first:
        return

    def start():
        for index, widget in enumerate(first):
            fade_in(widget, index * 18)

    QTimer.singleShot(0, first[0], start)
