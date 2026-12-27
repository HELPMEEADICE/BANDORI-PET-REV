"""Exercise both chat connectors without real network, clipboard or chat data."""

import json
import os
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from bandori_models.model_manager import ModelManager
from settings_window.pages import chat_integration as chat
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    monkeypatch.setattr(chat, "InfoBar", Mock())
    window = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"),
        show_launch=False,
    )
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    window._on_nav_selected("chat_integration")
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_previews_hide_tokens_and_explicit_copy_preserves_credentials(panel, monkeypatch):
    clipboard = Mock()
    monkeypatch.setattr(chat, "QApplication", Mock(clipboard=Mock(return_value=clipboard)))
    token = "example+&=?#%"
    panel._chat_integration_token_input.setText(token)
    panel._chat_integration_port_input.setText("41712")
    endpoint = "http://127.0.0.1:41712/chat-events"
    panel._chat_integration_copy_endpoint_btn.click()
    clipboard.setText.assert_called_once_with(endpoint)
    assert endpoint in panel._chat_integration_preview.toPlainText()
    assert "41712" in panel._chat_setup_group.summary.text()
    assert token not in panel._chat_integration_preview.toPlainText()
    assert token not in panel._chat_setup_group.summary.text()
    for edit in (panel._chat_integration_token_input, panel._napcat_token_input):
        assert not edit.isPasswordVisible()
        QTest.keyPress(edit.viewButton, Qt.Key.Key_Space)
        assert edit.isPasswordVisible()
        QTest.keyRelease(edit.viewButton, Qt.Key.Key_Space)
        assert not edit.isPasswordVisible()
    panel._chat_integration_copy_token_btn.click()
    clipboard.setText.assert_called_with(token)
    panel._chat_integration_copy_setup_btn.click()
    text = clipboard.setText.call_args.args[0]
    assert f"Authorization: Bearer {token}" in text
    assert parse_qs(urlsplit(text.split("GET ")[1].splitlines()[0]).query)["token"] == [token]


def test_local_probe_saves_first_and_uses_a_snapshot(panel, monkeypatch):
    events = []
    panel.settings_changed.connect(events.append)
    timer = Mock()
    monkeypatch.setattr(chat, "QTimer", timer)
    manager = Mock()
    monkeypatch.setattr(chat, "QNetworkAccessManager", Mock(return_value=manager))
    save = Mock(return_value=False)
    monkeypatch.setattr(panel._cfg, "save", save)
    panel._napcat_enabled.setChecked(True)
    button = panel._chat_integration_test_btn
    button.click()
    timer.singleShot.assert_not_called()
    assert not events and not panel._cfg.get("napcat_enabled")
    assert not panel._chat_integration_enabled.isChecked()
    assert not panel._cfg.get("chat_integration_enabled")
    assert not panel._cfg.get("chat_integration_token")
    save.return_value = True
    button.click()
    assert events[0]["napcat_enabled"] and events[0]["chat_integration_enabled"]
    token = events[0]["chat_integration_token"]
    assert token and not button.isEnabled()
    panel._chat_integration_token_input.setText("next draft")
    timer.singleShot.call_args.args[-1]()
    request, body = manager.post.call_args.args
    assert request.rawHeader("Authorization") == f"Bearer {token}".encode()
    assert json.loads(body) == panel._chat_integration_sample_event()
    reply = Mock()
    reply.error.return_value = chat.QNetworkReply.NetworkError.NoError
    reply.read.return_value = b'{"ok":true}'
    manager.finished.connect.call_args.args[0](reply)
    assert button.isEnabled()
    chat.InfoBar.success.assert_called_once()


class _Socket(QObject):
    connected = Signal()
    errorOccurred = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self.open = Mock()
        self.close = Mock()


def test_napcat_probe_leaves_http_disabled_and_encodes_token(panel, monkeypatch):
    monkeypatch.setattr("PySide6.QtWebSockets.QWebSocket", _Socket)
    panel._napcat_ws_url_input.setText("ws://127.0.0.1:3001/?type=qq")
    token = "sample+&=?#%"
    panel._napcat_token_input.setText(token)
    button = panel._napcat_test_btn
    button.click()
    assert not button.isEnabled()
    socket = button.findChild(_Socket)
    request = socket.open.call_args.args[0]
    assert parse_qs(request.url().query()) == {"type": ["qq"], "access_token": [token]}
    assert request.rawHeader("Authorization") == f"Bearer {token}".encode()
    socket.connected.emit()
    assert button.isEnabled() and not panel._chat_integration_enabled.isChecked()
    socket.close.assert_called_once()
    assert panel._napcat_status_label.text() == tr("SettingsWindow.napcat_status_connected")
    panel._napcat_token_input.clear()
    assert not panel._napcat_status_label.text()


def test_policy_summaries_and_independent_record_deletion(panel, monkeypatch):
    policy = panel._napcat_save_policy_combo
    for key in ("private_only", "overlay_only", "all"):
        policy.setCurrentIndex(policy.findData(key))
        assert panel._napcat_record_group.summary.text() == policy.currentText()
    panel._napcat_auto_reply_enabled.setChecked(True)
    panel._napcat_reply_group_at_only.setChecked(False)
    assert panel._napcat_reply_group.summary.text() == tr("SettingsWindow.napcat_at_hint")
    manager = Mock()
    manager.delete_external_chat.return_value = {"deleted_messages": 1}
    monkeypatch.setattr(chat, "DatabaseManager", Mock(return_value=manager))
    confirm = Mock()
    monkeypatch.setattr(QMessageBox, "warning", confirm)
    for kind in ("group", "private"):
        mode = getattr(panel, f"_napcat_{kind}_retention_mode_combo")
        days = getattr(panel, f"_napcat_{kind}_retention_days_spin")
        assert not days.isEnabled()
        mode.setCurrentIndex(mode.findData("auto"))
        assert days.isEnabled() and (days.minimum(), days.maximum()) == (1, 3650)
        button = next(b for b in panel._napcat_record_group.findChildren(chat.ToolButton)
                      if b.accessibleName() == tr(f"SettingsWindow.napcat_delete_{kind}"))
        confirm.return_value = QMessageBox.StandardButton.No
        button.click()
        manager.delete_external_chat.assert_not_called()
        confirm.return_value = QMessageBox.StandardButton.Yes
        button.click()
        manager.delete_external_chat.assert_called_once_with(chat_type=kind)
        manager.close.assert_called_once()
        manager.reset_mock()
