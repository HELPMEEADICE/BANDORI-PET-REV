import json
from pathlib import Path
import shutil

import pytest

from tests.native_runtime import EXT, executable, running


def test_main_process_exports_its_pid_to_owned_helpers(tmp_path):
    with running(tmp_path, options=("--settings", "--chat")) as h:
        h.call("radial.open", character="anon")
        for kind in ("pet", "settings", "chat", "radial"):
            assert h.start(h.child(kind))["owner"] == str(h.proc.pid)


def test_tray_exit_defers_quit_until_context_menu_unwinds():
    tray = Path("native/pet_backend/crates/pet-platform/src/win_tray.rs").read_text(encoding="utf-8")
    owner = Path("native/pet_backend/crates/bandori-host/src/services.rs").read_text(encoding="utf-8")
    assert "if let Some(action) = state.menu() {" in tray
    assert "tx.try_send(Event::Tray(action))" in owner
    assert "Action::Exit => self.stop()" in owner


@pytest.mark.parametrize("mode", ["tray", "external", "forced", "stalled", "external-stalled"])
def test_exit_drains_children_and_reports_escalation(tmp_path, mode):
    forced = mode in {"forced", "stalled", "external-stalled"}
    plan = "chat.stalled" if "stalled" in mode else "chat.ignore" if forced else "chat.slow"
    with running(tmp_path, options=("--chat",), plans=(plan,)) as h:
        pet, chat = h.pet(), h.child("chat")
        h.expected_exit = int(forced)
        h.call("runtime.subscribe", topics=["process.exited"])
        if mode.startswith("external"):
            h.proc.stdin.close()
        else:
            h.call("runtime.shutdown")
            h.proc.stdin.close()
    lines = (tmp_path / ".runtime/host.log").read_text(encoding="utf-8").splitlines()
    assert sum("forced child termination" in line for line in lines) == int(forced)
    assert sum("reaped" in line and str(chat) in line for line in lines) == 1
    assert sum("reaped" in line and str(pet) in line for line in lines) == 1
    assert h.logs(pet, "done") == ["pet"]
    if "stalled" not in mode:
        assert h.recorded(chat, "stdin", '{"kind":"shutdown"') == ['{"kind":"shutdown"}']
    assert h.logs(chat, "done") == ([] if forced else ["chat"])


def test_failed_start_and_already_finished_are_reaped_once(tmp_path):
    with running(tmp_path, missing=("chat_process",)) as h:
        h.pet()
        h.call("runtime.subscribe", topics=["process.exited"])
        dest = tmp_path / ("chat_process"+EXT)
        dest.write_bytes(b"invalid executable")
        assert "error" in h.receive(h.request("chat.open"))
        assert not any(c["kind"] == "chat" for c in h.status()["children"])
        shutil.copy2(executable("examples/runtime_peer"), dest)
        h.call("chat.open")
        pid = h.child("chat")
        h.write(pid, dict(op="exit"))
        h.until(lambda _: any(evt["data"]["pid"] == pid for evt in h.events))
        assert [evt["data"]["pid"] for evt in h.events] == [pid]


def test_settings_cleanup_never_force_terminates_workers():
    source = Path("settings_window/settings_window.py").read_text(encoding="utf-8")
    cleanup = source.split("    def _cleanup_workers(self) -> bool:", 1)[1].split("    def _make_theme_widget", 1)[0]
    assert "worker.terminate()" not in cleanup


def test_settings_process_handles_shutdown_ipc():
    source = Path("settings_process.py").read_text(encoding="utf-8")
    assert 'elif line in ("SHUTDOWN", "CLOSE_SETTINGS"):' in source
    shutdown = source.split('            elif line in ("SHUTDOWN", "CLOSE_SETTINGS"):', 1)[1].split(
        "    def send_ipc_heartbeat", 1
    )[0]
    assert "window._keep_alive_on_close = False" in shutdown
    assert "window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)" in shutdown
    assert "QTimer.singleShot(0, close_for_shutdown)" in shutdown


@pytest.mark.parametrize("compact", [False, True])
def test_chat_shutdown_writes_one_frame_before_closing_channel(tmp_path, compact):
    config = {"compact_ai_window_enabled": compact, "compact_ai_window_auto_hide": False}
    with running(tmp_path, options=() if compact else ("--chat",), config=config) as h:
        h.pet()
        pid = h.child("compact" if compact else "chat")
        h.call("runtime.shutdown")
        h.proc.stdin.close()
    commands = [json.loads(raw) for raw in h.logs(pid, "stdin")]
    assert commands.count({"kind": "shutdown"}) == 1
    assert commands[-1] == {"kind": "shutdown"}
    assert h.logs(pid, "done")


@pytest.fixture
def managed_settings(tmp_path):
    with running(tmp_path / "owner", options=("--settings",)) as h:
        yield h, h.child("settings")


def test_settings_apply_recovers_lost_ack_or_times_out_and_can_retry(tmp_path, monkeypatch, managed_settings):
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from bandori_core.config_manager import ConfigManager
    from bandori_core.settings_bus import deliver_screen_reply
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
    h, ui = managed_settings
    # Emulate the wizard installing the selected costume after the initial
    # catalog scan. A missing model must be rejected even with a valid receipt.
    shutil.copytree(h.root / "models/anon/live_default", h.root / "models/kasumi/default")
    def pump():
        loop = QEventLoop()
        QTimer.singleShot(90, loop.quit)
        loop.exec()
    def respond(query):
        assert query.startswith("SCREEN_SETTINGS_QUERY\t")
        assert "result" in h.managed(ui, *query.split("\t"))
        deliver_screen_reply(w, h.recorded(ui, "stdin", "SCREEN_SETTINGS_ACK\t")[-1])
    w._show_launch = True
    w._on_apply()
    app.processEvents()
    pump()  # Neither copy of the first command arrived, no reply possible.
    assert not w.closed and not w.launches and not w._launched and not w.model_payloads
    w._ipc_output = respond
    w._on_apply()
    patch = w.settings_payloads[-1].copy()
    assert not patch.pop("screen_awareness_test_requested")
    operation = patch.pop("screen_settings_operation")
    # Never exercise the user's OS login setting in automated tests.
    patch.pop("auto_start", None)
    assert h.applied(ui, patch, operation=operation)["accepted"]
    assert not w.closed and not w.launches and not w._cfg.get("screen_awareness_enabled")
    pump()  # Lost original ACK: query must finish the first-run wizard exactly once.
    assert w.closed and w.launches == 1 and w.model_payloads == [("kasumi", "default")]
    assert w._cfg.get("screen_awareness_enabled") and h.saved()["screen_awareness_enabled"]
    assert h.saved()["character"] == "kasumi" and h.pet("kasumi")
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


def test_shutdown_survives_failed_notification_and_output_callbacks(tmp_path):
    with running(tmp_path, options=("--chat",)) as h:
        chat, pet = h.child("chat"), h.pet()
        h.write(chat, "not-json", "[]", "not-json", dict(op="crash"))
        h.until(lambda s: all(c["pid"] != chat for c in s["children"]))
        assert any("runtime event failed" in line for line in h.errors)
        assert h.pet() == pet
        h.call("runtime.shutdown")
        h.proc.stdin.close()
    assert h.logs(pet, "done") == ["pet"]
    assert sum("reaped" in line for line in h.errors) == 2
