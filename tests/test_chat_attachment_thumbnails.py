import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QSize
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication
import pytest

from chat_window.widgets import ChatImagePreview, ComposerAttachmentCard


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


def test_chat_preview_keeps_a_thumbnail_and_opens_the_original(app, tmp_path):
    path = tmp_path / "attachment.png"
    image = QImage(2560, 1440, QImage.Format.Format_ARGB32)
    image.fill(QColor("cornflowerblue"))
    assert image.save(str(path))

    preview = ChatImagePreview({"type": "image", "path": str(path)})
    assert preview._pixmap.height() <= round(preview._MAX_HEIGHT * preview.devicePixelRatioF())
    assert preview.size() == QSize(260, 146)
    preview.set_preview_width(500)
    assert preview.size() == QSize(338, 190)

    preview._show_image_preview()
    dialog = preview._preview_dialog
    try:
        app.processEvents()
        assert dialog.isVisible()
        assert dialog._pixmap.size() == image.size()
    finally:
        dialog.close()
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)


def test_composer_keeps_only_the_center_crop(app, tmp_path):
    path = tmp_path / "panorama.png"
    image = Image.new("RGB", (3072, 256), "red")
    image.paste("green", (1408, 0, 1664, 256))
    image.save(path)

    card = ComposerAttachmentCard({"type": "image", "path": str(path)})
    assert not card._pixmap.isNull()
    assert card._pixmap.width() == card._pixmap.height() <= round(64 * card.devicePixelRatioF())
    thumbnail = card._pixmap.toImage()
    assert thumbnail.pixelColor(0, 0) == QColor("green")
    assert thumbnail.pixelColor(thumbnail.width() - 1, thumbnail.height() - 1) == QColor("green")


def test_chat_preview_uses_the_orientation_of_the_original(app, tmp_path):
    path = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (1200, 400), "blue")
    exif = image.getexif()
    exif[274] = 6
    image.save(path, exif=exif)

    preview = ChatImagePreview({"type": "image", "path": str(path)})
    original = QPixmap(str(path)).size()
    assert preview._source_size == original
    assert (preview._pixmap.height() > preview._pixmap.width()) == (original.height() > original.width())


def test_missing_image_still_uses_the_placeholder(app, tmp_path):
    attachment = {"type": "image", "path": str(tmp_path / "missing.png")}
    preview = ChatImagePreview(attachment)
    card = ComposerAttachmentCard(attachment)

    assert preview.size() == QSize(220, 52)
    assert preview._pixmap.isNull()
    assert card._pixmap.isNull()
