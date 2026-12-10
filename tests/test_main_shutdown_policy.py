from pathlib import Path
import pytest


def test_main_process_exports_its_pid_to_owned_helpers():
    source = Path("main.py").read_text(encoding="utf-8")
    assert 'os.environ["BANDORI_PET_MAIN_PID"] = str(os.getpid())' in source


def test_tray_exit_defers_quit_until_context_menu_unwinds():
    source = Path("main.py").read_text(encoding="utf-8")
    assert "exit_action.triggered.connect(lambda: QTimer.singleShot(0, quit_all))" in source


def test_main_shutdown_uses_cooperative_nonblocking_process_close():
    source = Path("main.py").read_text(encoding="utf-8")
    assert "notify_child_processes_shutdown()" in source
    assert "QTimer.singleShot(50, _quit_when_reminders_stop)" in source
    assert "app.aboutToQuit.connect(notify_child_processes_shutdown)" in source
    assert "app.aboutToQuit.connect(lambda: close_settings_process(force=False, wait=False))" in source
    assert "app.aboutToQuit.connect(lambda: close_pet_processes(force=False, wait=False))" in source


def test_main_force_exit_watchdog_does_not_depend_on_qt_event_loop():
    source = Path("main.py").read_text(encoding="utf-8")
    quit_source = source.split("    def quit_all():", 1)[1].split("    def init_ipc_server", 1)[0]
    assert "threading.Timer" in quit_source
    assert "QTimer.singleShot(1500, _force_exit)" not in quit_source
    assert "scheduler.has_running_workers()" in quit_source


def test_napcat_reply_overlay_requires_successful_send():
    source = Path("main.py").read_text(encoding="utf-8")
    finished = source.split("        def _on_finished(full_text", 1)[1].split("        def _on_error", 1)[0]
    assert "reply_sent = client.send_reply(" in finished
    assert "if reply_sent:" in finished


def test_napcat_timeout_suppresses_late_reply_and_has_cleanup_fallback():
    source = Path("main.py").read_text(encoding="utf-8")
    reply_flow = source.split("    def _napcat_generate_reply", 1)[1].split("    def read_ipc_messages", 1)[0]
    assert 'cleanup_state["timed_out"] = True' in reply_flow
    assert 'if cleanup_state["timed_out"]:' in reply_flow
    assert "force_cleanup_timer.timeout.connect(_force_timeout_cleanup)" in reply_flow
    assert "worker.cancel()" in reply_flow
    assert "worker.terminate()" not in reply_flow


def test_settings_cleanup_never_force_terminates_workers():
    source = Path("settings_window/settings_window.py").read_text(encoding="utf-8")
    cleanup = source.split("    def _cleanup_workers(self) -> bool:", 1)[1].split("    def _make_theme_widget", 1)[0]
    assert "worker.terminate()" not in cleanup


def test_settings_process_handles_shutdown_ipc():
    source = Path("settings_process.py").read_text(encoding="utf-8")
    assert 'elif line == "SHUTDOWN":' in source
    shutdown = source.split('            elif line == "SHUTDOWN":', 1)[1].split(
        "    def send_ipc_heartbeat", 1
    )[0]
    assert "window._keep_alive_on_close = False" in shutdown
    assert "window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)" in shutdown
    assert "QTimer.singleShot(0, close_for_shutdown)" in shutdown


def test_chat_process_uses_immediate_shutdown_path():
    process_source = Path("chat_process.py").read_text(encoding="utf-8")
    window_source = Path("chat_window/chat_window.py").read_text(encoding="utf-8")
    assert "window.request_immediate_shutdown()" in process_source
    assert "def request_immediate_shutdown(self):" in window_source
    assert "(0.25 if self._immediate_shutdown else 1.5)" in window_source
    assert "100 if self._immediate_shutdown else 1000" in window_source


def test_settings_apply_recovers_lost_ack_or_times_out_and_can_retry(tmp_path, monkeypatch):
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from bandori_core.config_manager import ConfigManager
    from bandori_core.settings_bus import SettingsRelay, commit_settings_patch, deliver_screen_reply
    from settings_window.pages.screen_awareness import ScreenAwarenessPageMixin
    from tests.test_settings_apply_save_semantics import _ApplyHarness
    app = QApplication.instance() or QApplication([])
    class Harness(_ApplyHarness):
        _request_screen_save = ScreenAwarenessPageMixin._request_screen_save
        accept_screen_receipt = ScreenAwarenessPageMixin.accept_screen_receipt
    w = Harness()
    w._cfg = ConfigManager(tmp_path / "settings.json")
    w._screen_awareness_enabled = True
    w._screen_draft = lambda: {"screen_awareness_enabled": True}
    monkeypatch.setattr("settings_window.pages.screen_awareness._RECEIPT_DELAYS_MS", (5, 5))
    owner = ConfigManager(tmp_path / "settings.json")
    emitted = []
    relay = SettingsRelay(lambda line, **kw: emitted.append(line))
    def pump():
        loop = QEventLoop()
        QTimer.singleShot(90, loop.quit)
        loop.exec()
    def respond(query):
        assert query.startswith("SCREEN_SETTINGS_QUERY\t")
        relay.query(query.partition("\t")[2])
        deliver_screen_reply(w, emitted[-1])
    def unexpected():
        raise AssertionError("Apply must not start a paid test")
    w._show_launch = True
    w._on_apply()
    app.processEvents()
    pump()  # Neither copy of the first command arrived, no reply possible.
    assert not w.closed and not w.launches and not w._launched and not w.model_payloads
    w._ipc_output = respond
    w._on_apply()
    assert relay.accept(w.settings_payloads[-1].copy(), lambda patch: commit_settings_patch(owner, patch), unexpected)
    assert not w.closed and not w.launches and not w._cfg.get("screen_awareness_enabled")
    pump()  # Lost original ACK: query must finish the first-run wizard exactly once.
    assert w.closed and w.launches == 1 and w.model_payloads == [("kasumi", "default")]
    assert w._cfg.get("screen_awareness_enabled") and owner.get("screen_awareness_enabled")
    respond("SCREEN_SETTINGS_QUERY\t" + w.settings_payloads[-1]["screen_settings_operation"])
    assert w.launches == 1 and len(w.settings_payloads) == 2
    clean = Harness()
    clean._cfg = ConfigManager(tmp_path / "settings.json")
    clean._screen_awareness_enabled = True
    clean._screen_awareness_settings_data = clean._screen_draft = lambda: {"screen_awareness_enabled": True}
    clean._show_launch = True
    clean._on_apply()
    assert clean.closed and clean.launches == 1 and "screen_settings_operation" not in clean.settings_payloads[-1]


@pytest.mark.parametrize("old_first,old_accepted", [(True, True), (True, False), (False, True), (False, False)])
def test_only_current_visible_apply_can_finish(tmp_path, monkeypatch, old_first, old_accepted):
    from unittest.mock import Mock
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QApplication
    from bandori_core.config_manager import ConfigManager
    from settings_window.pages.screen_awareness import ScreenAwarenessPageMixin
    from settings_window.settings_window import SettingsWindow
    from tests.test_settings_apply_save_semantics import _ApplyHarness
    app = QApplication.instance() or QApplication([])
    class Harness(_ApplyHarness):
        _request_screen_save = ScreenAwarenessPageMixin._request_screen_save
        accept_screen_receipt = ScreenAwarenessPageMixin.accept_screen_receipt
    w = Harness()
    w._keep_alive_on_close = w._show_launch = w._screen_awareness_enabled = True
    w._dispose_live2d_preview = lambda: None
    w._detail_image_pixmap_cache = {}
    w._cfg = ConfigManager(tmp_path / "settings.json")
    w._screen_draft = lambda: {"screen_awareness_interval_minutes": 7}
    error = Mock()
    monkeypatch.setattr("settings_window.pages.screen_awareness.InfoBar.error", error)
    w.show()
    w._on_apply()
    old = dict(operation=w.settings_payloads[-1]["screen_settings_operation"], accepted=old_accepted, sequence=1)
    SettingsWindow.closeEvent(w, QCloseEvent())
    assert not w.isVisible() and not w._launched
    w.show()
    w._screen_draft = lambda: {"screen_awareness_interval_minutes": 9}
    w._on_apply()
    new = dict(operation=w.settings_payloads[-1]["screen_settings_operation"], accepted=True, sequence=2)
    if old_first:
        w.accept_screen_receipt(old)
        assert w._launched and not w.closed and not w.launches and not w.model_payloads
        if old_accepted:
            assert w._cfg.get("screen_awareness_interval_minutes") == 7
    w.accept_screen_receipt(new)
    if not old_first:
        w.accept_screen_receipt(old)
    assert w._cfg.get("screen_awareness_interval_minutes") == 9
    assert w.closed and w.launches == 1 and len(w.model_payloads) == 1
    error.assert_not_called()
    w.hide()
    app.processEvents()
