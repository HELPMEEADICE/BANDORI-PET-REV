"""Theme-aware icons for window chrome and the collection switch."""
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from bandori_models.collections_data import collection_icon_path


def collection_icon(revue: bool, *, dark=False) -> QIcon:
    path = collection_icon_path(revue)
    if not revue or not path.endswith("revue_starlight.png"):
        return QIcon(path)

    # The game's monochrome notification mark is a transparent white mask.
    mark = QPixmap(path)
    if mark.isNull():
        return QIcon(collection_icon_path(False))
    with QPainter(mark) as painter:
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(mark.rect(), QColor("#ffbd57" if dark else "#d02b48"))
    return QIcon(mark)
