"""Phone link UI tests use only synthetic devices, links, probes and temporary settings."""

import os
import time
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from bandori_companion import companion_security
from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.pages import companion
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(companion, "QThreadPool", Mock())
    monkeypatch.setattr(companion, "_service_state", Mock(return_value="running"))
    monkeypatch.setattr(companion_security, "local_host_candidates", lambda: ["192.0.2.5", "2001:db8::1"])
    monkeypatch.setattr(companion_security, "CompanionSecurityStore", Mock())
    monkeypatch.setattr(companion, "InfoBar", Mock())
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "test.json"), show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("companion")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_phone_options_keep_drafts_and_only_save_explicitly(panel, tmp_path):
    options = panel._companion_options
    assert not options.toggle.isChecked()
    QTest.keyClick(options.toggle, Qt.Key.Key_Return)
    assert options.toggle.isChecked()
    panel._companion_name.setText("Desk")
    panel._companion_port.setText("48474")
    QTest.keyClick(panel._companion_tts_route, Qt.Key.Key_Down)
    QTest.keyClick(options.toggle, Qt.Key.Key_Space)
    assert not options.toggle.isChecked()
    assert "48474" in options.summary.text()
    assert panel._companion_tts_route.currentText() in options.summary.text()
    panel._refresh_companion_service_status()
    assert panel._cfg.get("companion_port") == 38474
    panel._companion_save_button.click()
    saved = ConfigManager(tmp_path / "test.json")
    assert saved.get("companion_port") == 48474
    assert saved.get("companion_device_name") == "Desk"
    assert saved.get("companion_tts_routing") == "both"
    assert saved.get("companion_enabled") is False


def test_phone_service_keeps_one_probe_and_discards_obsolete_status(panel):
    panel._companion_enabled.setChecked(True)
    panel._companion_save_button.click()
    old = panel._companion_probe
    panel._refresh_companion_service_status()
    companion.QThreadPool.globalInstance().start.assert_called_once_with(old)
    panel._companion_port.setText("5555")
    panel._companion_save_button.click()
    old.run()
    QApplication.processEvents()
    assert "38474" not in panel._companion_service_status.text()
    panel._companion_probe.run()
    QApplication.processEvents()
    assert panel._companion_probe is None
    assert "[2001:db8::1]:5555" in panel._companion_service_status.text()
    panel._refresh_companion_service_status()
    task = panel._companion_probe
    task.config.saved_values = Mock(side_effect=RuntimeError("busy"))
    companion._service_state.side_effect = OSError()
    task.run()
    QApplication.processEvents()
    assert panel._companion_probe is None
    assert tr("SettingsWindow.companion_starting") in panel._companion_service_status.text()


def test_pairing_saves_first_preserves_copy_fallback_and_hides_expired_code(panel, monkeypatch):
    import qrcode

    monkeypatch.setattr(companion, "QApplication", Mock())
    store = companion_security.CompanionSecurityStore.return_value
    store.issue_pairing.return_value = {
        "uri": "not-a-real-pairing-code", "payload": {"expiresAt": int(time.time() * 1000) + 120000},
    }
    panel._companion_pair_button.click()
    assert panel._cfg.get("companion_enabled")
    assert store.issue_pairing.call_args.kwargs["profile_key"] == panel._cfg.active_user_profile()["key"]
    assert store.issue_pairing.call_args.kwargs["port"] == 38474
    assert panel._companion_pairing_box.isVisible()
    assert not panel._companion_qr.pixmap().isNull()
    monkeypatch.setattr(qrcode, "make", Mock(side_effect=ValueError()))
    panel._companion_pair_button.click()
    assert panel._companion_qr.text() == tr("SettingsWindow.companion_qr_unavailable")
    panel._companion_copy_button.click()
    copy_text = companion.QApplication.clipboard.return_value.setText
    copy_text.assert_called_once_with("not-a-real-pairing-code")
    panel._companion_expires = 1
    panel._companion_copy_button.click()
    assert panel._companion_pairing_box.isHidden()
    assert not panel._companion_pairing_uri.toPlainText()
    copy_text.assert_called_once()


def test_pairing_does_not_enable_service_on_failed_save(panel, monkeypatch):
    monkeypatch.setattr(panel._cfg, "save", Mock(return_value=False))
    panel._companion_pair_button.click()
    assert not panel._companion_enabled.isChecked()
    assert not panel._cfg.get("companion_enabled")
    companion_security.CompanionSecurityStore.return_value.issue_pairing.assert_not_called()
    companion.InfoBar.error.assert_called_once()


def test_paired_device_requires_confirmation_and_reloads_after_revoke(panel, monkeypatch):
    device = {"name": "Sample phone", "id": "example-id", "last_seen_at": 0}
    panel._cfg.set("companion_paired_devices", [device])
    panel._refresh_companion_devices()
    button = panel._companion_devices_widget.findChild(companion.PushButton)
    assert device["name"] in button.accessibleName()
    revoke = companion_security.CompanionSecurityStore.return_value.revoke
    monkeypatch.setattr(QMessageBox, "exec", Mock(side_effect=[
        QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
    ]))
    button.click()
    revoke.assert_not_called()
    panel._cfg.set("companion_paired_devices", [])
    button.click()
    revoke.assert_called_once_with(device["id"])
    assert not panel._companion_device_rows
