"""Real Qt queued callbacks and the Rust owner's private settings endpoint."""
from concurrent.futures import Future
from contextlib import contextmanager
import io
import json
import os
import threading
import time
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import delete, isValid

from bandori_core.config_manager import ConfigManager
from bandori_core.runtime_client import RuntimeClient
from settings_window.transactions import ConfigWriter, commit_settings, config_action, saved_fields
from tests.native_settings import active_settings


class Page(QWidget):
    def __init__(self, cfg, client):
        super().__init__()
        self._cfg = cfg
        self._config_writer = ConfigWriter(self, cfg, client)
        self.events = []

    @config_action
    def edit(self, fps):
        self._cfg.set("fps", fps)
        try:
            yield commit_settings(self)
        except OSError:
            self.events.append(("failed", fps))
            return False
        assert threading.current_thread() is threading.main_thread()
        self.events.append(("saved", fps))
        return True

    @config_action
    def chain(self, fps):
        if not (yield self.edit(fps)):
            return False
        self.events.append(("follow-up", fps))
        return True

    @config_action
    def refresh(self):
        return (yield saved_fields(self, ["alarms", "screen_awareness_enabled"]))


@pytest.fixture
def gui():
    return QApplication.instance() or QApplication([])


def pump(app, check):
    until = time.monotonic() + 6
    while not check():
        assert time.monotonic() < until
        app.processEvents()
        time.sleep(0.002)


@contextmanager
def attached(tmp_path, app):
    with active_settings(tmp_path / "保存 race", config={"fps": 45}) as session:
        output = io.BytesIO()
        client = RuntimeClient(output, lambda _: None)
        page = Page(ConfigManager(session.path), client)
        h = session.host
        read, write = os.pipe()
        client.start(read)
        os.close(read)

        def reply(number):
            pump(app, lambda: len(output.getvalue().splitlines()) >= number)
            request = output.getvalue().splitlines()[number - 1].decode("utf-8")
            frame = json.loads(request.split("\t", 1)[1])
            h.write(session.pid, request)
            def responses():
                for row in h.recorded(session.pid, "stdin", "RUNTIME\t"):
                    decoded = json.loads(row.split("\t", 1)[1])
                    if decoded.get("id") == frame["id"]:
                        return row
            h.until(lambda _: responses())
            os.write(write, (responses() + "\n").encode("utf-8"))
            return frame

        try:
            yield page, session, reply
        finally:
            os.close(write)
            client.close()
            page._config_writer.close()
            if isValid(page):
                page.deleteLater()


def test_pages_do_not_block_the_gui_or_overwrite_newer_edits(tmp_path, gui):
    with attached(tmp_path, gui) as (page, session, reply), patch.object(
            page._cfg, "save", side_effect=AssertionError("managed page wrote the file")):
        first = page.chain(52)
        assert isinstance(first, Future)
        second = page.edit(45)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append("alive"))
        pump(gui, lambda: ticks)
        assert page.events == [] and not first.done() and not second.done()
        assert session.value("fps") == 45
        request = reply(1)
        assert request["method"] == "config.patch" and request["params"]["expected"] == {"fps": 45}
        pump(gui, first.done)
        assert first.result() is True and session.value("fps") == 52 and page._cfg.get("fps") == 45
        assert page.events == [("saved", 52), ("follow-up", 52)]
        assert reply(2)["params"]["expected"] == {"fps": 52}
        pump(gui, second.done)
        assert second.result() is True and session.value("fps") == 45
        assert not page._cfg.pending_changes()


def test_configuration_conflict_aborts_the_follow_up_and_protects_external_change(tmp_path, gui):
    with attached(tmp_path, gui) as (page, session, reply):
        result = page.chain(58)
        session.host.call("config.patch", changes={"fps": 67})
        reply(1)
        pump(gui, result.done)
        assert not result.result()
        assert page.events == [("failed", 58)] and session.value("fps") == 67
        assert page._cfg.pending_changes() == {"fps": 58}


def test_hyprland_consent_requires_the_private_settings_pipe(tmp_path, gui):
    key = "wayland_hyprland_global_pointer_allowed"
    with attached(tmp_path, gui) as (page, session, reply):
        host = session.host
        denied = host.receive(host.request("config.patch", changes={key: True}))
        assert "error" in denied and host.saved().get(key) is not True
        for number, allowed in enumerate((True, False), start=1):
            page._cfg.set(key, allowed)
            saved = page._config_writer.save()
            assert reply(number)["params"]["changes"] == {key: allowed}
            pump(gui, saved.done)
            assert saved.result() is True and host.saved()[key] is allowed
            assert "error" in host.receive(host.request("config.get", key=key))
        assert not page._cfg.pending_changes()


def test_private_invalidation_read_is_restricted_to_watched_settings(tmp_path, gui):
    with attached(tmp_path, gui) as (page, session, reply):
        result = page.refresh()
        assert reply(1)["method"] == "settings.values"
        pump(gui, result.done)
        assert result.result() == {"alarms": [], "screen_awareness_enabled": False}
        h = session.host
        assert h.receive(h.request("settings.values", keys=["alarms"]))["error"]["code"] == "forbidden"
        for method in ("companion.issue_pairing", "companion.revoke"):
            assert h.receive(h.request(method))["error"]["code"] == "forbidden"
        rejected = page._config_writer.read(["llm_api_key"])
        reply(2)
        pump(gui, rejected.done)
        with pytest.raises(OSError):
            rejected.result()


def test_close_discards_late_reply_without_widget_access(tmp_path, gui):
    with attached(tmp_path, gui) as (page, session, reply):
        pending = page.chain(58)
        writer = page._config_writer
        events = page.events
        writer.close()
        delete(page)
        reply(1)
        gui.processEvents()
        assert not events and session.value("fps") == 58
        assert not writer._pending and pending.cancelled()


def test_offline_editor_commits_in_storage_worker(tmp_path, gui):
    path = tmp_path / "isolated.json"
    cfg = ConfigManager(path)
    page = Page(cfg, None)
    save = ConfigManager.save
    calls = []

    def observe(snapshot, **options):
        calls.append(threading.current_thread())
        return save(snapshot, **options)

    try:
        with patch.object(ConfigManager, "save", observe):
            result = page.edit(56)
            pump(gui, result.done)
            assert result.result() and ConfigManager(path).get("fps") == 56
            assert len(calls) == 1 and calls[0] is not threading.current_thread()
    finally:
        page._config_writer.close()
        page.deleteLater()
