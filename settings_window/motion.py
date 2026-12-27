"""Short, local animations for the settings window."""

from itertools import islice

from PySide6.QtCore import (
    QAbstractAnimation, QCoreApplication, QEasingCurve, QEvent, QPointF, QPropertyAnimation, QTimer,
    QVariantAnimation, Signal,
)
from PySide6.QtWidgets import QAbstractScrollArea, QGraphicsOpacityEffect, QStyle, QVBoxLayout, QWidget
from shiboken6 import isValid


def can_animate(widget: QWidget) -> bool:
    return (
        widget.isVisible()
        and not widget.window().isMinimized()
        and widget.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, widget) > 0
        and not widget.visibleRegion().isEmpty()
    )


class RevealPanel(QWidget):
    """Clip a full-size form during a reversible disclosure animation."""

    progressChanged = Signal(float)

    def __init__(self, toggle):
        super().__init__(toggle.parentWidget())
        self._toggle = toggle
        self._unbounded = self.maximumHeight()
        self.body = QWidget(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.body)
        self._progress = 0.0
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(200)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.animation.valueChanged.connect(self._advance)
        self.animation.finished.connect(self._finish)

    def setExpanded(self, expanded):
        self._expanded = expanded
        if self._progress == float(expanded) or not can_animate(self._toggle):
            self._finish()
            return

        direction = QAbstractAnimation.Direction
        self.animation.setDirection(direction.Forward if expanded else direction.Backward)
        if self.animation.state() == QAbstractAnimation.State.Running:
            return

        self.body.show()
        if self.isHidden():
            # Hidden rows still have their old width. Give them a layout pass
            # behind a closed clip so stacked fields can reflow before we
            # measure the animation target, including after a window resize.
            self.setFixedHeight(0)
            self.show()
            self._sync_layout()
        self._width = None
        self._advance(self._progress)
        self.animation.start()

    def _advance(self, progress):
        # Measure at the available width, even before the first show or when
        # resizing mid-transition. The outer panel clips, the rows never shrink.
        width = self.parentWidget().layout().contentsRect().width()
        if self._width != width:
            self._width = width
            height = self.body.heightForWidth(width) if self.body.hasHeightForWidth() else self.body.sizeHint().height()
            self._height = max(height, self.body.minimumSizeHint().height(), 0)
            self.body.setMinimumHeight(self._height)
        self._progress = progress
        self.setFixedHeight(round(self._height * progress))
        self._sync_layout()
        self.progressChanged.emit(progress)

    def _sync_layout(self):
        # Each layout posts a request to its parent. Settle just this chain
        # before Qt paints a resized panel inside the previous card geometry.
        parent = self.parentWidget()
        while parent is not None and parent.isVisible():
            QCoreApplication.sendPostedEvents(parent, QEvent.Type.LayoutRequest)
            if isinstance(parent, QAbstractScrollArea) or parent.isWindow():
                break
            parent = parent.parentWidget()

    def _finish(self):
        self.animation.stop()
        self._progress = float(self._expanded)
        self.progressChanged.emit(self._progress)
        self.body.setVisible(self._expanded)
        self.setVisible(self._expanded)
        # Let wrapped labels and asynchronously loaded lists resize normally.
        self.body.setMinimumHeight(0)
        self.setMinimumHeight(0)
        self.setMaximumHeight(self._unbounded)
        self._sync_layout()

    def hideEvent(self, event):
        if self.animation.state() == QAbstractAnimation.State.Running:
            self._finish()
        super().hideEvent(event)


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
