"""Exercise model browsing and transfers without scanning or downloading real resources."""

import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.pages import download_manager as downloads
from settings_window.settings_window import SettingsWindow


class _Transfer(QObject):
    progress = Signal(dict)
    finished = Signal(dict)
    error = Signal(str)

    def __init__(self, keys, directory, parent, overwrite):
        super().__init__(parent)
        self.overwrite = overwrite
        self.target = directory / f"{keys[0]}.zst"

    def start(self):
        pass


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr("settings_window.motion.can_animate", lambda *_: False)
    monkeypatch.setattr(downloads, "MODELS_DIR", tmp_path)
    monkeypatch.setattr(downloads, "ModelPackageDownloadWorker", _Transfer)
    monkeypatch.setattr(downloads, "InfoBar", Mock())
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "test.json"), show_launch=False,
    )
    window._rescan_download_manager_models = Mock()
    window._download_manager_band_data = lambda: [
        {"id": "band", "display": "Band", "characters": ["first", "second", "third"]},
        {"id": "rs_school_demo", "display": "School", "characters": ["rs_101"]},
    ]
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window._page_scroll.setFixedWidth(410)
    window.show()
    window._ensure_page("download_management")
    window._download_manager_loaded = True
    window._on_nav_selected("download_management")
    entries = [
        dict(character=key, display=key.title(), archives=[], folders=[], catalogued=True, archive_size=0, folder_size=0)
        for key in ("first", "second", "third", "rs_101")
    ]
    entries[0].update(archives=[tmp_path / "first.zst"], archive_size=1024)
    entries[1].update(folders=[tmp_path / "second"], folder_size=2048)
    window._populate_download_management_page(entries)
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _set_status(panel, key):
    status = panel._download_manager_filter
    status.setCurrentIndex(status.findData(key))


def test_search_includes_school_and_package_alias_and_restores_disclosure(panel):
    band, school = [group for group, _ in panel._download_manager_groups.values()]
    assert band.toggle.isChecked() and not school.toggle.isChecked()
    assert "2/4" in panel._download_manager_summary.text()
    assert "3.0 KB" in panel._download_manager_summary.text()
    rows = panel._download_manager_rows
    assert rows["second"]["button"] is None
    assert "second" in rows["second"]["detail"].toolTip()
    search = panel._download_manager_search
    for term in ("School", "RS_101", "karen"):
        search.setText(term)
        assert not band.isVisible() and school.toggle.isChecked()
        assert rows["rs_101"]["card"].isVisible()
    search.setText("no matches here")
    assert panel._download_manager_empty.isVisible()
    search.clear()
    assert not panel._download_manager_empty.isVisible()
    assert band.toggle.isChecked() and not school.toggle.isChecked()
    _set_status(panel, "missing")
    assert rows["third"]["card"].isVisible()
    assert rows["third"]["divider"].isHidden()
    _set_status(panel, "local")
    assert rows["first"]["card"].isVisible() and rows["second"]["card"].isVisible()
    assert not rows["third"]["card"].isVisible() and school.isHidden()


def test_transfer_status_and_progress_survive_filters_and_retry(panel):
    rows = panel._download_manager_rows
    existing, new = rows["first"], rows["third"]
    existing["button"].click()
    new["button"].click()
    update, download = panel._download_manager_workers.values()
    assert update.overwrite and not download.overwrite
    assert not panel._download_manager_refresh_btn.isEnabled()
    _set_status(panel, "active")
    assert new["badge"].text() == tr("SettingsWindow.download_management_filter_active")
    download.progress.emit(dict(total_bytes=0, downloaded_bytes=1024, speed=2048))
    assert "1.0 KB" in new["progress_label"].text()
    assert "2.0 KB/s" in new["progress_label"].text()
    _set_status(panel, "local")
    download.progress.emit(dict(total_bytes=2**33, downloaded_bytes=2**32))
    _set_status(panel, "active")
    assert new["progress"].value() == 50
    assert "50%" in new["progress_label"].text()
    download.target.write_bytes(b"test")
    download.finished.emit({"downloaded": 1})
    assert new["card"].isHidden()
    assert new["button"].isEnabled() and new["button"].text() == tr("SettingsWindow.download_management_update")
    assert str(download.target) in new["detail"].toolTip()
    assert "3/4" in panel._download_manager_summary.text()
    panel._rescan_download_manager_models.assert_not_called()
    update.finished.emit({"failed": ["Error " + "w" * 200]})
    _set_status(panel, "failed")
    assert existing["card"].isVisible() and existing["progress_label"].isVisible()
    assert existing["badge"].text() == tr("SettingsWindow.download_management_filter_failed")
    QTest.qWait(30)
    assert panel._page_scroll.horizontalScrollBar().maximum() == 0
    panel._rescan_download_manager_models.assert_called_once()
    assert panel._download_manager_refresh_btn.isEnabled()
    existing["button"].click()
    assert existing["card"].isHidden()
    assert panel._download_manager_workers["first"].overwrite
    panel._download_manager_workers["first"].error.emit("Network error")
    assert existing["card"].isVisible() and existing["progress_label"].text() == "Network error"


def test_refresh_preserves_filters_and_ignores_obsolete_batches(panel, monkeypatch):
    class Scan(QObject):
        finished = Signal()
        sources = None

        def start(self):
            pass

    monkeypatch.setattr(downloads, "DownloadManagerScanWorker", Scan)
    panel._download_manager_search.setText("School")
    panel._download_manager_refresh_btn.click()
    scan = panel._download_manager_scan_worker
    assert scan is not None
    panel._download_manager_rows["rs_101"]["button"].click()
    assert not panel._download_manager_workers
    scan.finished.emit()
    assert panel._download_manager_refresh_btn.isEnabled()
    assert panel._download_manager_rows["rs_101"]["button"].isEnabled()
    assert panel._download_manager_search.text() == "School"
    old = panel._download_manager_render_generation
    panel._populate_download_management_page([])
    panel._render_download_manager_batch(old)
    assert not panel._download_manager_rows
    assert panel._download_manager_empty.isVisible()
