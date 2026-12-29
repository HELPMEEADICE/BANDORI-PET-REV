from pathlib import Path
import pytest


def test_main_process_exports_its_pid_to_owned_helpers():
    source = Path("main.py").read_text(encoding="utf-8")
    assert 'os.environ["BANDORI_PET_MAIN_PID"] = str(os.getpid())' in source


def test_tray_exit_defers_quit_until_context_menu_unwinds():
    source = Path("main.py").read_text(encoding="utf-8")
    assert "exit_action.triggered.connect(lambda: QTimer.singleShot(0, quit_all))" in source


def _run_owned_shutdown(mode):
    """Fresh QCoreApplication, not main: exercise actual OS children and Qt exit ordering."""
    import json
    import sys
    import threading
    from PySide6.QtCore import QCoreApplication, QProcess, QTimer
    from bandori_core.owned_processes import OwnedProcesses

    app = QCoreApplication([])
    if mode == "external-stalled":
        def shutdown():
            owner.shutdown(lambda: None, lambda: None, lambda: False, app.quit)
        owner = OwnedProcesses.for_application(app, shutdown)
        owner.WATCHDOG_SECONDS = 0.25
        app.aboutToQuit.connect(lambda: threading.Event().wait(5))
        QTimer.singleShot(0, app.quit)
        return owner.exit_code(app.exec())
    owner = OwnedProcesses(app)
    if mode == "stalled":
        owner.WATCHDOG_SECONDS = 0.15
        owner.shutdown(lambda: threading.Event().wait(5), lambda: None, lambda: False, app.quit)
        raise AssertionError("blocked owner returned without watchdog failure")

    out, err, completed = bytearray(), bytearray(), []
    workers = [mode == "external"]
    process = QProcess(app)
    process.setProgram(sys.executable)
    process.setArguments(["-I", "-u", "-c",
        "import sys; print('READY'); assert input() == 'shutdown'; "
        "print('ack', file=sys.stderr); assert input() == 'release'; "
        "print('terminal output'); print('terminal log', file=sys.stderr)"])
    if mode == "forced":
        owner.KILL_AFTER_MS = 80

    def shutdown():
        owner.shutdown(lambda: process.write(b"shutdown\n"), lambda: None, lambda: workers[0], app.quit)

    def before_quit():
        shutdown()
        owner.wait_for_shutdown()
        completed.append(("drained", len(completed), workers[0]))
    app.aboutToQuit.connect(before_quit)

    def read_out(p):
        data = bytes(p.readAllStandardOutput())
        out.extend(data)
        if b"READY" in data:
            QTimer.singleShot(0, app.quit if mode == "external" else shutdown)

    def read_err(p):
        data = bytes(p.readAllStandardError())
        err.extend(data)
        if b"ack" in data and mode != "forced":
            # Remain alive across a shutdown poll even with no reminder worker.
            QTimer.singleShot(75, p, lambda: p.write(b"release\n"))

    def finished(p):
        completed.append((p.state().name, out.decode().splitlines(), err.decode().splitlines()))
        if workers[0]:
            QTimer.singleShot(75, lambda: workers.__setitem__(0, False))
    owner.start(process, finished, read_err, read_out)
    rc = owner.exit_code(app.exec())
    print(json.dumps(completed))
    return rc


@pytest.mark.parametrize("mode", ["tray", "external", "forced", "stalled", "external-stalled"])
def test_exit_drains_children_and_reports_escalation(mode):
    import json
    import subprocess
    import sys
    proc = subprocess.run([sys.executable, "-c",
        "import sys; from tests.test_main_shutdown_policy import _run_owned_shutdown as run; "
        "sys.exit(run(sys.argv[1]))", mode], capture_output=True, text=True, timeout=8)
    assert proc.returncode == int(mode in {"forced", "stalled", "external-stalled"}), (proc.stderr, proc.stdout)
    if mode in {"stalled", "external-stalled"}:
        assert proc.stderr.splitlines() == ["Main shutdown did not drain before its deadline; forcing exit."]
        return
    end, drained = json.loads(proc.stdout)
    assert drained == ["drained", 1, False] and end[0] == "NotRunning"
    if mode == "forced":
        assert len(proc.stderr.splitlines()) == 1 and proc.stderr.startswith("Forcing owned child to exit:")
        assert end[1:] == [["READY"], ["ack"]]
    else:
        assert proc.stderr == ""
        assert end[1:] == [["READY", "terminal output"], ["ack", "terminal log"]]


def test_failed_start_and_already_finished_are_reaped_once(tmp_path, capsys):
    import sys
    from PySide6.QtCore import QCoreApplication, QEvent, QProcess
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from bandori_core.owned_processes import OwnedProcesses
    app = QApplication.instance() or QApplication([])
    owner = OwnedProcesses()
    seen = []
    def done(p):
        seen.append((p.program(), p.state()))
        owner.retire(p)  # Reentrant terminal cleanup must not deliver another receipt.
    absent = str(tmp_path / "nonexistent-program")
    for program in (absent, sys.executable):
        p = QProcess()
        p.setProgram(program)
        p.setArguments(["-I", "-c", "pass"])
        owner.start(p, done, lambda _: None)
        if program == absent:
            assert not p.waitForStarted(2000)
        else:
            assert p.waitForFinished(2000)
        owner.retire(p)
        QCoreApplication.sendPostedEvents(p, QEvent.Type.DeferredDelete)
        assert not isValid(p)
    assert seen == [(program, QProcess.ProcessState.NotRunning) for program in (absent, sys.executable)]
    assert f"Cannot start {absent}" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["success", "send_failed", "timeout", "reconnected", "socket_error", "cancelled"])
def test_napcat_reply_is_bound_to_connection_and_thread_lifetime(monkeypatch, case):
    import threading
    from contextlib import nullcontext
    from unittest.mock import Mock
    from PySide6.QtCore import QCoreApplication, QEvent, QThread, Signal
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from bandori_llm import llm_manager
    from bandori_services.napcat_replies import NapcatReplies

    app = QApplication.instance() or QApplication([])
    release = threading.Event()

    class Worker(QThread):
        finished = Signal(str, str, list)
        error = Signal(str)

        def run(self):
            if release.wait(3) and case != "cancelled":
                self.finished.emit("reply", "", [])

    worker = Worker(app)
    worker.cancel = Mock()
    monkeypatch.setattr(llm_manager, "NonStreamWorker", lambda *args: worker)
    monkeypatch.setattr(llm_manager, "build_system_prompt", lambda *args: "prompt")
    cfg = {"llm_api_url": "https://example.invalid", "llm_api_key": "fake", "llm_model_id": "model"}
    local = Mock()
    local.database.return_value = nullcontext(Mock(external_chat_context_text=lambda **kw: ""))
    replies = NapcatReplies(app, cfg, {"char": "kasumi"}, local, None)
    client = replies.client = Mock()
    client.send_reply.return_value = case == "success"
    if case == "socket_error":
        replies.client = None
        cfg.update(napcat_enabled=True, napcat_ws_url="ws://localhost")
        monkeypatch.setattr("bandori_services.napcat_adapter.NapcatClient", lambda *a, **kw: client)
        replies.start()
    try:
        replies._napcat_generate_reply({"raw_event": {}, "text": "test"})
        if case in ("timeout", "cancelled"):
            timer = replies.workers[worker]
            timer.start(0)
            app.processEvents()
            worker.cancel.assert_called_once()
        if case == "socket_error":
            changed = client.status_changed.connect.call_args.args[0]
            for status in ("error", "disconnected", "connecting", "connected"):
                changed(status)
            worker.cancel.assert_called_once()
        if case == "reconnected":
            replies.stop()
            replies.client = Mock()
            worker.cancel.assert_called_once()
        assert worker in replies.workers and isValid(worker)
    finally:
        release.set()
        assert worker.wait(3000)
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not replies.workers and not isValid(worker)
    assert client.send_reply.call_count == int(case in ("success", "send_failed"))
    assert local.post.call_count == int(case == "success")
    if case == "reconnected":
        replies.client.send_reply.assert_not_called()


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


@pytest.mark.parametrize("compact", [False, True])
def test_chat_shutdown_writes_one_frame_before_closing_channel(compact):
    from unittest.mock import Mock, call
    from bandori_core.native_chat import Child

    child = Child(None, compact=compact)
    pipe = child.process = Mock()
    pipe.bytesToWrite.return_value = 0
    pipe.write.side_effect = len
    child.stop()
    child.stop()
    assert child.retired
    assert not child.post(kind="focus")
    assert pipe.method_calls == [
        call.bytesToWrite(),
        call.write(b'{"kind":"shutdown"}\n'),
        call.closeWriteChannel(),
    ]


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


def test_shutdown_survives_failed_notification_and_output_callbacks(caplog):
    import sys
    from PySide6.QtCore import QProcess
    from PySide6.QtWidgets import QApplication
    from bandori_core.owned_processes import OwnedProcesses

    app = QApplication.instance() or QApplication([])
    owner = OwnedProcesses(app)
    child = QProcess()
    child.setProgram(sys.executable)
    child.setArguments(["-I", "-c", "input()"])
    seen = []

    def fail(*args):
        raise RuntimeError("consumer unavailable")

    def stop():
        child.write(b"quit\n")
        fail()

    owner.start(child, lambda _: seen.append("reaped"), stderr=fail,
                stdout=lambda _: seen.append("stdout"), request_stop=stop)
    assert child.waitForStarted(2000)
    owner.shutdown(fail, fail, lambda: False, lambda: seen.append("done"))
    try:
        assert child.waitForFinished(1000)
        owner._check_drained()
        assert seen == ["stdout", "reaped", "done"]
        assert not owner._children
        assert sum(r.name == "root" and bool(r.exc_info) for r in caplog.records) == 4
    finally:
        owner.exit_code(0)

@pytest.mark.parametrize("failure", [None, "start", "heartbeat", "end", "early_exit"])
def test_usage_session_owns_one_database_and_stops_heartbeat(monkeypatch, failure, caplog):
    from unittest.mock import Mock
    from PySide6.QtWidgets import QApplication
    from bandori_services.usage_session import UsageSession

    app = QApplication.instance() or QApplication([])
    factory = Mock()
    monkeypatch.setattr("bandori_core.database_manager.DatabaseManager", factory)
    usage = UsageSession(app)
    assert not usage._timer.isActive()
    if failure == "early_exit":
        usage.close()
        usage.start()
        factory.assert_not_called()
        return

    db = factory.return_value
    db.start_usage_session.return_value = 15
    if failure == "start":
        db.start_usage_session.side_effect = OSError("start")
        with pytest.raises(OSError, match="start"):
            usage.start()
        usage.close()
        db.close.assert_called_once_with()
        db.end_usage_session.assert_not_called()
        assert not usage._timer.isActive()
        return
    usage.start()
    usage.start()
    assert usage._timer.isActive()
    if failure == "heartbeat":
        db.heartbeat_usage_session.side_effect = OSError("busy")
    usage._timer.timeout.emit()
    if failure == "heartbeat":
        assert "Usage heartbeat failed" in caplog.text
    if failure == "end":
        db.end_usage_session.side_effect = OSError("end")
        with pytest.raises(OSError, match="end"):
            usage.close()
    usage.close()
    usage.close()
    usage.start()
    usage._timer.timeout.emit()
    assert not usage._timer.isActive()
    factory.assert_called_once_with()
    db.heartbeat_usage_session.assert_called_once_with(15)
    db.end_usage_session.assert_called_once_with(15)
    db.close.assert_called_once_with()
