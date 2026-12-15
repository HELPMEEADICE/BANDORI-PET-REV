"""Reveal the live settings window through an expanding hole in its old frame."""
from math import hypot

from PySide6.QtCore import QEasingCurve, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPainterPath
from PySide6.QtWidgets import QWidget


class CollectionReveal(QWidget):
    def __init__(self, window, origin, snapshot):
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setGeometry(window.rect())
        self.origin = origin
        self.snapshot = snapshot
        self.radius = 0
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(540)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(max(hypot(x - origin.x(), y - origin.y())
                                       for x in (0, self.width()) for y in (0, self.height())) + 2)
        self.animation.valueChanged.connect(self._advance)
        self.animation.finished.connect(self.deleteLater)
        self.show()
        self.raise_()
        self.animation.start()

    def _advance(self, radius):
        self.radius = radius
        self.update()

    def paintEvent(self, event):
        path = QPainterPath()
        path.addRect(self.rect())
        path.addEllipse(self.origin, self.radius, self.radius)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipPath(path)
            painter.drawPixmap(0, 0, self.snapshot)
