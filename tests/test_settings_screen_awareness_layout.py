import json
import os
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget
from bandori_core.config_manager import ConfigManager
from bandori_core.i18n_manager import tr
from settings_window.pages.reminder import ReminderPageMixin
from settings_window.pages.screen_awareness import ScreenAwarenessPageMixin
from bandori_core.settings_bus import SettingsRelay, commit_settings_patch
from settings_window.settings_window import SettingsWindow
from tests.test_config_save_result import _block_config_replace


class Card(ScreenAwarenessPageMixin, ReminderPageMixin, QWidget):
    settings_changed = Signal(object)
    apply_remote_settings = SettingsWindow.apply_remote_settings

    def _reminder_characters(self):
        return []

    def _schedule_proactive_save(self):
        pass


def test_card_save_test_and_ordered_snapshot(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = Card()
    path = tmp_path / "settings.json"
    owner = ConfigManager(path)
    assert owner.save()
    window._cfg = ConfigManager(path)
    card = window._build_screen_awareness_section(window)
    window.show()
    card.show()
    app.processEvents()
    assert card.findChild(QWidget, "carePolicySection").isVisible()
    button = next(
        b for b in card.findChildren(QPushButton) if b.text() == tr("SettingsWindow.screen_awareness_test")
    )
    calls, lines = [], []
    def deliver(line, **kw):
        kind, raw = line.split("\t", 1)
        value = json.loads(raw)
        lines.append((kind, value))
        if kind == "SCREEN_STATUS":
            window.apply_screen_status(value)
        elif kind == "SCREEN_SETTINGS_ACK":
            window.accept_screen_receipt(value)
        elif not kw.get("exclude_peer_id"):
            window.apply_remote_settings(value)
    relay = SettingsRelay(deliver)
    def dispatch():
        calls.append(True)
        relay.round_status(dict(epoch=10, request=len(calls), revision=1, code="main", next_at=""))
    window.settings_changed.connect(lambda data: relay.accept(
        data, lambda patch: commit_settings_patch(owner, patch), dispatch, "settings-peer"))
    window._screen_awareness_enabled.setChecked(True)
    before = path.read_bytes()
    with _block_config_replace(path):
        button.click()
    assert path.read_bytes() == before and not owner.get("screen_awareness_enabled")
    assert not window._cfg.get("screen_awareness_enabled") and window._screen_awareness_enabled.isChecked()
    assert not calls and not relay.latest_settings_line
    assert [kind for kind, _ in lines] == ["SCREEN_STATUS", "SCREEN_SETTINGS_ACK"]
    assert tr("ScreenRound.save_failed") in window._screen_status_label.text()
    button.click()
    assert calls == [True] and ConfigManager(path).get("screen_awareness_enabled")
    assert window._cfg.get("screen_awareness_enabled") and owner.get("screen_awareness_enabled")
    latest = relay.latest_settings_line
    accepted = json.loads(latest.split("\t", 1)[1])
    assert "last_care_at" not in accepted["proactive_care_policy"]
    assert "screen_awareness_test_requested" not in accepted and "screen_settings_operation" not in accepted
    first = relay.status["operation"]
    window._screen_awareness_include_window_title.setChecked(True)
    before = path.read_bytes()
    with _block_config_replace(path):
        button.click()
    failure = relay.status.copy()
    assert failure["code"] == "save_failed" and failure["operation"] != first
    relay.round_status(dict(epoch=10, request=1, revision=2, code="presented", next_at=""))
    assert relay.status == failure and relay.latest_settings_line == latest and path.read_bytes() == before
    assert not window._cfg.get("screen_awareness_include_window_title") and not owner.get("screen_awareness_include_window_title")
    relay.replay()
    assert window._screen_awareness_include_window_title.isChecked() and calls == [True]
    reopened = Card()
    reopened._cfg = ConfigManager(path)
    reopened._build_screen_awareness_section(reopened)
    window = reopened
    relay.replay_status()
    assert tr("ScreenRound.save_failed") in reopened._screen_status_label.text()
    assert not reopened._screen_awareness_include_window_title.isChecked() and calls == [True]
    window.close()


def test_confirmed_import_waits_for_owner_and_retries_preserved_package(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from PySide6.QtWidgets import QMessageBox
    from settings_window.pages.data import DataManagementPageMixin
    from settings_window.constants import DATA_PACKAGE_FORMAT
    class ImportCard(DataManagementPageMixin, Card):
        _llm_config_widgets_ready = SettingsWindow._llm_config_widgets_ready
    app = QApplication.instance() or QApplication([])
    page = ImportCard()
    path = tmp_path / "cfg.json"
    owner = ConfigManager(path)
    assert owner.save()
    page._cfg = ConfigManager(path)
    page._build_screen_awareness_section(page)
    page.show()
    page._screen_awareness_include_window_title.setChecked(True)  # Existing uncommitted draft.
    package = tmp_path / "package.json"
    receiver = dict(llm_api_url="https://new-main.invalid", llm_model_id="new-main",
                    llm_aux_api_url="https://new-aux.invalid", llm_aux_model_id="new-aux")
    package.write_text(json.dumps({"format": DATA_PACKAGE_FORMAT, "sections": {
        "llm": {"config": receiver},
        "screen_awareness": {"config": {"screen_awareness_enabled": True, "screen_awareness_model_mode": " AUX "}},
        "reminders": {"config": {"proactive_care_policy": {"global_cooldown_minutes": 8, "last_care_at": "forged"}}}
    }}), encoding="utf-8")
    page._get_data_open_file_name = lambda *_: (str(package), "")
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Yes)
    from settings_window.pages.data import InfoBar
    success = Mock(wraps=InfoBar.success)
    monkeypatch.setattr("settings_window.pages.data.InfoBar.success", success)
    commands = []
    def broadcast(line, **_):
        if line.startswith("SETTINGS\t"):
            accepted = json.loads(line.split("\t", 1)[1])
            disk = ConfigManager(path)
            for key, value in dict(receiver, screen_awareness_model_mode="aux").items():
                assert key in accepted and disk.get(key) == owner.get(key) == value
        if line.startswith("SCREEN_SETTINGS_ACK\t"):
            page.accept_screen_receipt(json.loads(line.partition("\t")[2]))
    relay = SettingsRelay(broadcast)
    def submit(data):
        commands.append(data.copy())
        relay.accept(data, lambda p: commit_settings_patch(owner, p), lambda: commands.append("charged"))
    page.settings_changed.connect(submit)
    before = path.read_bytes()
    with _block_config_replace(path):
        page._import_data_package()
    app.processEvents()
    assert not success.called and not relay.latest_settings_line and path.read_bytes() == before
    assert not page._cfg.get("screen_awareness_enabled") and not owner.get("screen_awareness_enabled")
    assert page._screen_awareness_include_window_title.isChecked()
    package.unlink()  # Retry must use the retained confirmation, not a changed/reopened file.
    retry = next(b for b in page.findChildren(QPushButton) if b.text() == tr("SettingsWindow.data_import_retry"))
    retry.click()
    app.processEvents()
    success.assert_called_once()
    assert ConfigManager(path).get("screen_awareness_enabled") and page._cfg.get("screen_awareness_enabled")
    assert page._cfg.get("screen_awareness_model_mode") == "aux"
    assert all(page._cfg.get(key) == value for key, value in receiver.items())
    assert page._screen_awareness_interval.value() == 8 and page._screen_awareness_enabled.isChecked()
    assert all(c["screen_settings_operation"] and not c["screen_awareness_test_requested"] for c in commands)
    assert len(commands) == 2 and "last_care_at" not in commands[1]["proactive_care_policy"]
    page.close()


def test_disclosure_keyboard_focus_and_repeated_parent_destruction(capfd):
    import gc
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid
    from settings_window.widgets import DisclosureSection
    app = QApplication.instance() or QApplication([])
    for _ in range(4):
        parent = QWidget()
        layout = QVBoxLayout(parent)
        first = QPushButton("first", parent)
        drawer = DisclosureSection("options", parent)
        layout.addWidget(first)
        layout.addWidget(drawer)
        parent.show()
        parent.activateWindow()
        app.processEvents()
        first.setFocus()
        QTest.keyClick(first, Qt.Key.Key_Tab)
        assert drawer.toggle.hasFocus()
        for key in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Space):
            expanded = drawer.body.isVisible()
            QTest.keyClick(drawer.toggle, key)
            assert drawer.body.isVisible() != expanded
            assert drawer.toggle.isChecked() == drawer.body.isVisible()
        parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not isValid(drawer)
        del drawer, parent, layout, first
        gc.collect()
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("width", [600, 800])
def test_common_controls_fit_and_advanced_options_are_keyboard_accessible(tmp_path, width):
    app = QApplication.instance() or QApplication([])
    window = Card()
    window._cfg = ConfigManager(tmp_path / "settings.json")
    window._cfg.set("screen_awareness_model_mode", "aux")
    card = window._build_screen_awareness_section(window)
    QVBoxLayout(window).addWidget(card)
    window.resize(width, 1000)
    window.show()
    app.processEvents()
    try:
        assert window.width() == width
        assert window._screen_vision_warning.isVisible()
        assert window._screen_privacy_label.text() == tr("SettingsWindow.screen_privacy_aux")
        for control in (
            window._screen_awareness_character, window._screen_awareness_interval,
            window._screen_awareness_model_mode, window._screen_awareness_display_mode,
        ):
            position = control.mapTo(card, QPoint())
            assert position.x() >= 0
            assert position.x() + control.width() <= card.width()
            assert control.isVisible()
        assert not window._screen_awareness_max_width.isVisible()
        assert not window._care_rules_drawer.body.isVisible()
        window._screen_options.toggle.setFocus()
        QTest.keyClick(window._screen_options.toggle, Qt.Key.Key_Return)
        assert window._screen_awareness_max_width.isVisible()
        window._screen_awareness_include_window_title.setChecked(True)
        assert window._screen_options.summary.property("privacySensitive") is True
        QTest.keyClick(window._screen_options.toggle, Qt.Key.Key_Space)
        assert not window._screen_awareness_include_window_title.isVisible()
        window._care_rules_drawer.toggle.setFocus()
        QTest.keyClick(window._care_rules_drawer.toggle, Qt.Key.Key_Return)
        assert window._care_rules_drawer.body.isVisible()

        # Configuring the auxiliary connection must clear the warning even
        # when no screen control changes its value during the refresh.
        window._cfg.set("llm_aux_model_id", "configured-vision-model")
        window._load_screen_awareness_controls()
        assert not window._screen_vision_warning.isVisible()
        window.apply_screen_status({"code": "vision_unavailable"})
        assert window._screen_status_label.text() == tr("ScreenRound.vision_unavailable")
        assert window._screen_status_banner.property("statusTone") == "error"
    finally:
        window.close()
