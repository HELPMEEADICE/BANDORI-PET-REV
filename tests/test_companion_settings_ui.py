"""Phone link UI tests use only synthetic devices, links, probes and temporary settings."""

import os
import threading
import time
from concurrent.futures import Future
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
from settings_window.transactions import ConfigWriter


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


def wait_until(check):
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline
        QApplication.processEvents()
        time.sleep(0.005)


class ManagedPairing:
    def __init__(self):
        self.saved = Future()
        self.calls = []
        self.requests = []
        self.release = threading.Event()
        self.cancelled = threading.Event()

    def request(self, method, params, *, timeout):
        self.requests.append((method, params))
        return 1, self.saved

    def worker_call(self, method, params, cancelled, *, timeout):
        self.calls.append((threading.get_ident(), method, params))
        deadline = time.monotonic() + timeout
        while not self.release.wait(0.005):
            if cancelled():
                self.cancelled.set()
                return None
            assert time.monotonic() < deadline
        if method == "companion.revoke":
            return True
        return {"uri": "synthetic-pairing", "expiresAt": int(time.time() * 1000) + 120000}


@pytest.fixture
def managed_pair(panel):
    client = panel._runtime_client = ManagedPairing()
    writer = panel._config_writer = ConfigWriter(panel, panel._cfg, client)
    yield client
    writer.close()
    client.release.set()


def test_managed_pairing_waits_for_save_and_displays_only_one_private_response(
        panel, managed_pair, monkeypatch):
    runtime = managed_pair
    gui = threading.get_ident()
    render = []
    original = companion._qr_png

    def encode(uri):
        render.append(threading.get_ident())
        return original(uri)

    monkeypatch.setattr(companion, "_qr_png", encode)
    panel._companion_pair_button.click()
    panel._companion_pair_button.click()
    assert not panel._companion_pair_button.isEnabled()
    assert len(runtime.requests) == 1
    assert runtime.requests[0][0] == "config.patch"
    assert runtime.requests[0][1]["changes"]["companion_enabled"] is True
    assert not runtime.calls
    runtime.saved.set_result({"revision": 1})
    wait_until(lambda: runtime.calls)
    assert runtime.calls[0][0] != gui
    assert runtime.calls[0][1:] == (
        "companion.issue_pairing", {"profile_key": panel._companion_profile(), "port": 38474},
    )
    assert not panel._companion_pairing_box.isVisible()
    panel._companion_pair_button.click()
    runtime.release.set()
    wait_until(panel._companion_pair_button.isEnabled)
    assert panel._companion_pairing_uri.toPlainText() == "synthetic-pairing"
    assert not panel._companion_qr.pixmap().isNull()
    assert render == [runtime.calls[0][0]]
    assert len(runtime.calls) == 1
    companion_security.CompanionSecurityStore.assert_not_called()


def test_closing_managed_pairing_discards_a_late_reply(panel, managed_pair):
    panel._companion_pair_button.click()
    managed_pair.saved.set_result({"revision": 1})
    wait_until(lambda: managed_pair.calls)
    panel._config_writer.close()
    wait_until(managed_pair.cancelled.is_set)
    assert panel._companion_pairing_box.isHidden()
    assert not panel._companion_pairing_uri.toPlainText()
    assert not panel._companion_expires
    companion.InfoBar.error.assert_not_called()


def test_failed_private_call_never_switches_to_offline_credentials(panel, managed_pair):
    managed_pair.worker_call = Mock(side_effect=ConnectionError("private channel closed"))
    panel._companion_pair_button.click()
    managed_pair.saved.set_result({"revision": 1})
    wait_until(panel._companion_pair_button.isEnabled)
    managed_pair.worker_call.assert_called_once()
    companion_security.CompanionSecurityStore.assert_not_called()
    companion.InfoBar.error.assert_called_once()
    assert panel._companion_pairing_box.isHidden()
    assert not panel._companion_pairing_uri.toPlainText()


def test_late_qr_after_profile_change_is_not_displayed(panel, managed_pair, monkeypatch):
    panel._companion_pair_button.click()
    managed_pair.saved.set_result({"revision": 1})
    wait_until(lambda: managed_pair.calls)
    monkeypatch.setattr(panel, "_companion_profile", lambda: "different-profile")
    managed_pair.release.set()
    wait_until(panel._companion_pair_button.isEnabled)
    assert not panel._companion_pairing_uri.toPlainText()
    assert panel._companion_pairing_box.isHidden()


def test_managed_revoke_only_removes_the_confirmed_public_row(panel, managed_pair, monkeypatch):
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Yes)
    panel._refresh_companion_devices([
        {"name":"one","id":"1", "credential_hash":"private"},
        {"name":"two","id":"2", "credential_hash":"private"},
    ])
    panel._revoke_companion_device("2")
    wait_until(lambda: managed_pair.calls)
    assert not panel._companion_devices_widget.isEnabled()
    assert len(panel._companion_device_rows) == 2
    assert managed_pair.calls[0][0] != threading.get_ident()
    assert managed_pair.calls[0][1:] == ("companion.revoke", {"device_id": "2"})
    managed_pair.release.set()
    wait_until(panel._companion_devices_widget.isEnabled)
    assert panel._companion_device_rows == [("one", "1", None)]
    assert not managed_pair.requests
    companion_security.CompanionSecurityStore.assert_not_called()


def test_offline_identity_is_created_by_storage_worker(panel, tmp_path):
    writer = panel._config_writer = ConfigWriter(panel, panel._cfg, None)
    gui = threading.get_ident()
    threads = []

    def issue(**kwargs):
        threads.append(threading.get_ident())
        assert ConfigManager(tmp_path / "test.json").get("companion_enabled")
        return {"uri": "offline-test", "payload": {"expiresAt": int(time.time() * 1000) + 120000}}

    companion_security.CompanionSecurityStore.return_value.issue_pairing.side_effect = issue
    try:
        panel._companion_pair_button.click()
        wait_until(panel._companion_pair_button.isEnabled)
        assert len(threads) == 1 and threads[0] != gui
        assert panel._companion_pairing_uri.toPlainText() == "offline-test"
        assert companion_security.CompanionSecurityStore.call_args.args[0] is not panel._cfg
    finally:
        writer.close()
