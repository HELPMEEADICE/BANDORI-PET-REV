import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from bandori_audio import asr_manager
from settings_window.pages.asr import ASRPageMixin
from settings_window.settings_window import SettingsWindow


class _Harness(ASRPageMixin, QWidget):
    settings_changed = Signal(object)
    _cleanup_workers = SettingsWindow._cleanup_workers
    _config_save_deferred = SettingsWindow._config_save_deferred

    def __init__(self):
        super().__init__()
        self._retired_settings_workers = []
        self.data = {}
        self._cfg = Mock(get=self.data.get)
        self.page = self._build_asr_page()
        self.updates = []
        self.settings_changed.connect(self.updates.append)

    def _make_theme_widget(self, widget):
        return widget

    def _connect_theme_changed(self, callback):
        pass


class _Download(QObject):
    progress = Signal(int)
    error = Signal(str)
    finished = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.start = Mock()
        self.cancel = Mock()
        self.isRunning = Mock(return_value=True)
        self.wait = Mock()


class _DeviceQuery(_Download):
    devices = Signal(list)


class _TestSession(_Download):
    device = Signal(str)
    recording = Signal()
    transcribing = Signal()
    partial = Signal(str)
    transcribed = Signal(str)
    cancelled = Signal()

    def stop(self):
        self.transcribing.emit()


class ASRSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.ready = Mock(return_value=False)
        self.last_device = Mock(return_value="")
        backend = patch.multiple(
            asr_manager, model_ready=self.ready, last_device=self.last_device,
            ASRDownloadWorker=_Download, ASRTestSession=_TestSession, ASRDeviceQuery=_DeviceQuery,
        )
        backend.start()
        self.addCleanup(backend.stop)
        self.h = _Harness()
        self.addCleanup(self.h.deleteLater)
        self.addCleanup(self.h.page.deleteLater)
        self.addCleanup(self.h.page.close)

    def test_languages_legacy_settings_and_recording_limits(self):
        h = self.h
        self.assertEqual(
            [h._asr_language.itemData(i) for i in range(h._asr_language.count())],
            ["auto", "zh", "en", "ja", "ko", "yue"],
        )
        h.data.update(asr_language="ja", asr_insert_mode="replace")
        h._load_asr_config()
        self.assertEqual(h._asr_language.currentData(), "ja")
        for value, expected in ((float("inf"), 60), (None, 60), (-10, 3), (400, 300)):
            h.data.update(asr_language="", asr_max_record_seconds=value, asr_insert_mode="invalid")
            h._load_asr_config()
            self.assertEqual(h._current_asr_config(), {
                "asr_enabled": False, "asr_language": "auto", "asr_insert_mode": "append",
                "asr_device": "auto",
                "asr_streaming": True, "asr_auto_send": False, "asr_max_record_seconds": expected,
            })

    def test_save_only_notifies_chat_after_success(self):
        h = self.h
        h._cfg.save.return_value = False
        with patch("settings_window.pages.asr.InfoBar.error") as error:
            self.assertFalse(h._save_asr_config())
            error.assert_called_once()
        self.assertFalse(h.updates)
        h._cfg.save.return_value = True
        with patch("settings_window.pages.asr.InfoBar.success"):
            self.assertTrue(h._save_asr_config())
        self.assertEqual(h.updates, [h._current_asr_config()])

    def test_progress_cancel_retry_and_download_without_changing_preferences(self):
        h = self.h
        self.assertFalse(h._asr_test_button.isEnabled())
        h._asr_download_button.click()
        first = h._asr_download_worker
        first.progress.emit(38)
        self.assertEqual(h._asr_progress.value(), 38)
        h._asr_download_button.click()
        first.cancel.assert_called_once()
        self.assertFalse(h._asr_download_button.isEnabled())
        first.finished.emit()
        self.assertTrue(h._asr_download_button.isEnabled())
        h._asr_download_button.click()
        h._asr_download_worker.error.emit("disk full")
        h._asr_download_worker.finished.emit()
        self.assertIn("disk full", h._asr_model_error.text())
        self.assertFalse(h._asr_test_button.isEnabled())
        h._asr_download_button.click()
        self.ready.return_value = True
        h._asr_download_worker.finished.emit()
        self.assertTrue(h._asr_model_error.isHidden())
        self.assertTrue(h._asr_test_button.isEnabled())
        self.assertFalse(h._asr_enabled.isChecked())
        h._cfg.save.assert_not_called()

    def test_test_uses_draft_and_replaces_preview_without_saving_or_sending(self):
        h = self.h
        self.ready.return_value = True
        h._refresh_asr_model()
        h._asr_auto_send.setChecked(True)
        h._asr_language.setCurrentIndex(h._asr_language.findData("ko"))
        h._asr_max_record_seconds.setValue(22)
        h._asr_test_button.click()
        session = h._asr_test_session
        session.start.assert_called_once_with("ko", True, 22, "auto")
        self.assertFalse(h._asr_download_button.isEnabled())
        session.recording.emit()
        session.partial.emit("안")
        session.partial.emit("안녕")
        self.assertEqual(h._asr_test_result.toPlainText(), "안녕")
        h._asr_test_button.click()
        self.assertFalse(h._asr_test_button.isEnabled())
        session.transcribed.emit("안녕하세요.")
        session.finished.emit()
        self.assertEqual(h._asr_test_result.toPlainText(), "안녕하세요.")
        self.assertTrue(h._asr_test_button.isEnabled())
        self.assertFalse(h.updates)
        h._cfg.save.assert_not_called()

    def test_hiding_page_cancels_mic_and_discards_preview(self):
        h = self.h
        self.ready.return_value = True
        h.page.show()
        h._asr_test_button.click()
        session = h._asr_test_session
        session.recording.emit()
        session.partial.emit("test")
        h.page.hide()
        session.cancel.assert_called_once()
        session.cancelled.emit()
        session.finished.emit()
        self.assertEqual(h._asr_test_result.toPlainText(), "")
        self.assertIsNone(h._asr_test_session)

    def test_non_streaming_failure_restores_controls(self):
        h = self.h
        self.ready.return_value = True
        h._refresh_asr_model()
        h._asr_streaming.setChecked(False)
        h._asr_device_combo.setCurrentIndex(h._asr_device_combo.findData("cpu"))
        h._asr_test_button.click()
        session = h._asr_test_session
        session.start.assert_called_once_with("auto", False, 60, "cpu")
        session.error.emit("no input device")
        session.finished.emit()
        self.assertIn("no input device", h._asr_test_result.toPlainText())
        self.assertTrue(h._asr_test_button.isEnabled())
        self.assertTrue(h._asr_download_button.isEnabled())
        self.assertTrue(h._asr_test_cancel.isHidden())

    def test_device_query_preserves_draft_and_gpu_identity_across_reordering(self):
        h = self.h
        self.ready.return_value = True
        combo = h._asr_device_combo
        self.assertIsNone(h._asr_device_query)
        h.page.show()
        query = h._asr_device_query
        query.start.assert_called_once()
        self.assertFalse(h._asr_refresh_button.isEnabled())
        self.assertEqual([combo.itemData(i) for i in range(combo.count())], ["auto", "cpu"])
        combo.setCurrentIndex(combo.findData("cpu"))
        cards = [("vulkan:one", "GPU A"), ("vulkan:two", "GPU B")]
        query.devices.emit(cards)
        query.finished.emit()
        self.assertEqual(combo.currentData(), "cpu")
        self.assertEqual(combo.count(), 4)
        combo.setCurrentIndex(combo.findData("vulkan:two"))
        h._asr_refresh_button.click()
        h._asr_device_query.devices.emit(list(reversed(cards)))
        h._asr_device_query.finished.emit()
        self.assertEqual(combo.currentText(), "GPU B")
        self.assertEqual(h._current_asr_config()["asr_device"], "vulkan:two")
        h._asr_test_button.click()
        h._asr_test_session.start.assert_called_once_with("auto", True, 60, "vulkan:two")
        h._asr_test_session.finished.emit()
        h._cfg.save.assert_not_called()
        with patch("settings_window.pages.asr.InfoBar.success"):
            h._save_asr_config()
        self.assertEqual(h.updates[0]["asr_device"], "vulkan:two")

    def test_missing_saved_gpu_is_preserved_until_reconnected_or_changed(self):
        h = self.h
        self.ready.return_value = True
        h.data.update(asr_device="vulkan:missing")
        h._load_asr_config()
        h.page.show()
        self.assertEqual(h._current_asr_config()["asr_device"], "vulkan:missing")
        h._asr_device_query.devices.emit([])
        h._asr_device_query.finished.emit()
        self.assertFalse(h._asr_device_notice.isHidden())
        self.assertFalse(h._asr_test_button.isEnabled())
        self.assertTrue(h._save_asr_config(show_info=False))
        h._cfg.set.assert_any_call("asr_device", "vulkan:missing")
        h._asr_refresh_button.click()
        h._asr_device_query.devices.emit([("vulkan:missing", "Reconnected GPU")])
        h._asr_device_query.finished.emit()
        self.assertEqual(h._asr_device_combo.currentText(), "Reconnected GPU")
        self.assertTrue(h._asr_test_button.isEnabled())
        self.assertTrue(h._asr_device_notice.isHidden())

    def test_failed_query_keeps_auto_cpu_and_selected_gpu_without_falling_back(self):
        h = self.h
        self.ready.return_value = True
        h.data.update(asr_device="vulkan:missing")
        h._load_asr_config()
        h.page.show()
        h._asr_device_query.error.emit("driver unavailable")
        h._asr_device_query.finished.emit()
        self.assertEqual(h._asr_device_notice.toolTip(), "driver unavailable")
        self.assertEqual(h._asr_device_combo.currentData(), "vulkan:missing")
        self.assertFalse(h._asr_test_button.isEnabled())
        for choice in ("auto", "cpu"):
            h._asr_device_combo.setCurrentIndex(h._asr_device_combo.findData(choice))
            self.assertTrue(h._asr_test_button.isEnabled())
            self.assertEqual(h._current_asr_config()["asr_device"], choice)

    def test_shutdown_cancels_device_query(self):
        h = self.h
        h.page.show()
        query = h._asr_device_query
        self.assertFalse(h._cleanup_workers())
        query.cancel.assert_called_once()
        query.finished.emit()
        self.assertIsNone(h._asr_device_query)

    def test_device_reflects_chat_and_the_current_test(self):
        h = self.h
        self.assertTrue(h._asr_device.text())
        self.ready.return_value = True
        self.last_device.return_value = "CPU · FP32"
        h.page.show()
        self.assertEqual(h._asr_device.text(), "CPU · FP32")
        previous_label = h._asr_device_label.text()
        h._asr_test_button.click()
        device = "Vulkan · NVIDIA GeForce RTX 4060 · FP32"
        h._asr_test_session.device.emit(device)
        self.assertNotEqual(h._asr_device_label.text(), previous_label)
        self.assertEqual(h._asr_device.text(), device)
        h._asr_test_session.finished.emit()
        self.assertEqual(h._asr_device_label.text(), previous_label)
        self.assertEqual(h._asr_device.text(), device)
        h.page.hide()
        h.page.show()
        self.assertEqual(h._asr_device.text(), "CPU · FP32")

    def test_close_retry_after_cancelled_download_is_deleted(self):
        h = self.h
        h._asr_download_button.click()
        worker = h._asr_download_worker
        self.assertFalse(h._cleanup_workers())
        worker.cancel.assert_called_once()
        worker.finished.emit()
        QCoreApplication.sendPostedEvents(worker, QEvent.Type.DeferredDelete)
        self.assertTrue(h._cleanup_workers())


if __name__ == "__main__":
    unittest.main()
