"""Decode settings thumbnails without retaining full-size source images."""

from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader


def read_scaled_image(path: str, data: bytes, size: QSize) -> QImage:
    def read(reader):
        reader.setAutoTransform(True)
        source_size = reader.size()
        if not source_size.isEmpty() and not size.isEmpty():
            reader.setScaledSize(source_size.scaled(size, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        if not image.isNull() and not size.isEmpty():
            image = image.scaled(size, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
        # Some archived portraits use an indexed palette with transparency.
        # Expand it before passing the image across threads to the GUI.
        if image.format() == QImage.Format.Format_Indexed8:
            image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        return image

    if path:
        image = read(QImageReader(path))
        if not image.isNull():
            return image
    if data:
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        return read(QImageReader(buffer))
    return QImage()
