"""Use the Rust owner, mapped control ring and real private settings pipe in Qt tests."""
from contextlib import contextmanager
import json

import pytest

from tests.native_runtime import Host, install


class SettingsSession:
    def __init__(self, host, *, first_run=False):
        self.host = host
        self.path = host.root / "config.json"
        self.pid = host.child("settings")
        self.observer = None if first_run else host.pet()
        self.replies = []
        host.call("runtime.subscribe", topics=["configuration.changed"])

    @property
    def latest_settings_line(self):
        if not self.observer:
            return None
        frames = self.host.recorded(self.observer, "control", "SETTINGS\t")
        return frames[-1] if frames else None

    def value(self, key):
        return self.host.call("config.get", key=key)["value"]

    @property
    def status(self):
        return json.loads(self.query("status").partition("\t")[2])

    @property
    def test_dispatched(self):
        return any(json.loads(line.partition("\t")[2])["code"] == "processing"
                   for line in self.host.recorded(self.pid, "stdin", "SCREEN_STATUS\t"))

    def submit(self, data):
        h = self.host
        h.events.clear()
        start = len(h.logs(self.pid, "stdin"))
        reply = h.managed(self.pid, "SETTINGS", json.dumps(data, ensure_ascii=False))
        self.replies[:] = [line for line in h.logs(self.pid, "stdin")[start:]
                           if line.startswith(("SCREEN_STATUS\t", "SCREEN_SETTINGS_ACK\t"))]
        if self.observer and "result" in reply:
            h.status()
            if h.events:
                changes = h.events[-1]["data"]["changes"]
                h.until(lambda _: self.latest_settings_line is not None
                        and json.loads(self.latest_settings_line.partition("\t")[2]) == changes)
        return "result" in reply

    def query(self, operation):
        h = self.host
        prefix = "SCREEN_STATUS\t" if operation == "status" else "SCREEN_SETTINGS_ACK\t"
        before = len(h.recorded(self.pid, "stdin", prefix))
        assert "result" in h.managed(self.pid, "SCREEN_SETTINGS_QUERY", operation)
        return h.wait_line(self.pid, "stdin", prefix, before + 1)

    def replay(self):
        # A new peer should receive the latest accepted settings only.
        h = self.host
        start = len(h.recorded(self.observer, "control", "SETTINGS\t"))
        h.write(self.pid, dict(op="shared", sender="test-new-chat", line="REGISTER\tCHAT"))
        return h.wait_line(self.observer, "control", "SETTINGS\t", start + 1)


@contextmanager
def active_settings(folder, *, first_run=False, config=None):
    stage = install(folder, config=config)
    if first_run:
        (stage / "config.json").unlink()
    host = Host(stage, options=("--settings",))
    try:
        yield SettingsSession(host, first_run=first_run)
    finally:
        try:
            host.stop()
        finally:
            if host.proc.poll() is None:
                host.proc.kill()
                host.proc.wait(5)


@pytest.fixture
def settings_runtime(tmp_path):
    with active_settings(tmp_path / "安装 settings") as session:
        yield session
