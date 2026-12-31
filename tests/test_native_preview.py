import os
from pathlib import Path
import subprocess
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication, QEvent, QProcess
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, QPixmap
import pytest

from bandori_core.native_pet import native_executable
from settings_window.widgets import Live2DPreviewBubble, Live2DPreviewRenderWidget


ROOT = Path(__file__).resolve().parents[1]
VRM = ROOT / "native/pet_backend/crates/pet-vrm/tests/fixtures"


def _wait(app, completed, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if completed():
            return
        time.sleep(0.005)
    raise AssertionError("preview process failed to settle")


def test_preview_displays_native_png_and_rescales_without_a_gl_context(tmp_path):
    app = QApplication.instance() or QApplication([])
    widget = Live2DPreviewRenderWidget()
    widget.resize(200, 240)
    image = QPixmap(50, 100)
    image.fill()
    output = str(tmp_path / "frame.png")
    assert image.save(output)
    widget._output = output
    widget._finished(0, None)
    assert not widget.pixmap().isNull()
    assert widget.pixmap().height() <= widget.height()
    widget.dispose()
    widget.deleteLater()
    app.processEvents()


def test_new_preview_request_cancels_the_old_process_before_starting(monkeypatch):
    app = QApplication.instance() or QApplication([])
    from unittest.mock import Mock
    from PySide6.QtCore import QProcess
    widget = Live2DPreviewRenderWidget()
    process = Mock()
    process.state.return_value = QProcess.ProcessState.Running
    widget._process = process
    widget.set_model_path("new.model3.json")
    process.kill.assert_called_once()
    assert widget._model_path == "new.model3.json"
    assert widget._serial != widget._active_serial
    widget.dispose()
    widget.deleteLater()
    app.processEvents()


def test_real_neocari_preview_exports_a_png(tmp_path):
    binary = native_executable(ROOT)
    models = [ROOT / "pixels/arisa.webp", VRM / "minimal-vrm0.vrm", VRM / "minimal-vrm1.vrm"]
    archive = ROOT / "models/kasumi.zst"
    unpacked = ROOT / "models/.cache/kasumi/live_default/model.json"
    if archive.is_file():
        models.append(str(archive) + "::live_default/model.json")
    elif unpacked.is_file():
        models.append(unpacked)
    for i, model in enumerate(models):
        output = tmp_path / f"preview {i}.png"
        result = subprocess.run([
            str(binary), "--render-preview", str(model), "--output", str(output), "--root", str(tmp_path),
        ], capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        image = QImage(str(output))
        assert not image.isNull() and image.hasAlphaChannel()
        assert any(image.pixelColor(x, y).alpha() for x in range(0, image.width(), 3)
                   for y in range(0, image.height(), 3))


@pytest.mark.parametrize("during_render", [False, True])
def test_bubble_replaces_pending_native_frames_and_reaps_on_close(tmp_path, monkeypatch, during_render):
    from bandori_core import process_utils
    monkeypatch.setattr(process_utils, "app_data_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    bubble = Live2DPreviewBubble()
    widget = bubble._live2d_widget
    directory = Path(widget._directory.name)
    process = widget._process
    widget.set_model_path(str(VRM / "minimal-vrm0.vrm"))
    widget.set_model_path(str(VRM / "minimal-vrm1.vrm"))
    widget.set_model_path(str(ROOT / "pixels/arisa.webp"))
    assert process.state() != QProcess.ProcessState.NotRunning
    if not during_render:
        _wait(app, lambda: process.state() == QProcess.ProcessState.NotRunning
              and widget._pixmap is not None)
        assert widget._active_serial == widget._serial == 3
        assert not widget._pixmap.isNull()
        assert not widget.toolTip()
        assert not list(directory.glob("*.png"))
    bubble.deleteLater()
    _wait(app, lambda: not directory.exists())


def test_bad_preview_does_not_poison_subsequent_frames(tmp_path, monkeypatch):
    from bandori_core import process_utils
    monkeypatch.setattr(process_utils, "app_data_dir", lambda: tmp_path)
    app = QApplication.instance() or QApplication([])
    widget = Live2DPreviewRenderWidget()
    directory = Path(widget._directory.name)
    widget.set_model_path(str(tmp_path / "missing.model3.json"))
    _wait(app, lambda: bool(widget.toolTip()))
    assert widget._pixmap is None
    widget.set_model_path(str(ROOT / "pixels/arisa.webp"))
    _wait(app, lambda: widget._pixmap is not None)
    assert not widget.toolTip() and not widget._pixmap.isNull()
    widget.deleteLater()
    _wait(app, lambda: not directory.exists())
