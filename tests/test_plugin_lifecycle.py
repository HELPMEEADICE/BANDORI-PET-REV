"""Qt object ownership across nested plugin RPC calls."""
import os
from threading import Event
from uuid import uuid4

import pytest
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from plugin_system.bridge import PluginComponentBridge
from plugin_system.paths import plugin_paths
from plugin_system.protocol import RpcPeer
from plugin_system.supervisor import PluginSupervisor


@pytest.fixture
def components(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", "lifecycle-" + uuid4().hex)
    monkeypatch.setenv("BANDORI_PLUGIN_RPC_NAME", "")
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "")
    host = PluginSupervisor(paths=plugin_paths(tmp_path))
    bridge = PluginComponentBridge("settings")
    try:
        yield app, host, bridge
    finally:
        bridge.close()
        host.close()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def drain(app, host, bridge):
    # Let both endpoints observe EOF before checking ownership. A DeferredDelete
    # needs an explicit flush when no outer app.exec() is running.
    for _ in range(100):
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if not host._peers and bridge.peer is None:
            break
        QTest.qWait(5)
    for parent in (host, bridge):
        assert not parent.findChildren(RpcPeer)
        assert not parent.findChildren(QLocalSocket)
    assert not host.findChildren(QTimer)
    assert not host._sessions and not host._peers and not host._component_peers


def test_repeated_close_releases_connections_and_never_schedules_reconnect(components):
    app, host, bridge = components
    changes = []
    bridge.connected_changed.connect(changes.append)
    for _ in range(12):
        assert bridge.connect()
        bridge.close()
        bridge.close()
        drain(app, host, bridge)
        assert not bridge._connect_timer.isActive()
    assert changes == [True, False] * 12


def test_rejected_auth_retries_without_retaining_failed_peers(components, monkeypatch):
    app, host, bridge = components
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", "invalid")
    for _ in range(3):
        assert not bridge.connect()
        drain(app, host, bridge)
        assert bridge._connect_timer.isActive()
    monkeypatch.setenv("BANDORI_PLUGIN_COMPONENT_TOKEN", host.component_token)
    assert bridge.connect()
    assert not bridge._connect_timer.isActive()
    next(iter(host._peers)).socket.abort()
    drain(app, host, bridge)
    assert bridge._connect_timer.isActive()


def test_close_during_handshake_cancels_pending_connection(components, monkeypatch):
    app, host, bridge = components
    reentrant = []
    authenticate = host._authenticate

    def close_during_auth(peer, params):
        result = authenticate(peer, params)
        reentrant.append(bridge.connect())
        bridge.close()
        return result

    monkeypatch.setattr(host, "_authenticate", close_during_auth)
    assert not bridge.connect()
    assert reentrant == [False]
    drain(app, host, bridge)
    assert not bridge._connect_timer.isActive()
    monkeypatch.setattr(host, "_authenticate", authenticate)
    assert bridge.connect()


def test_close_during_update_stops_follow_up_work(components, monkeypatch):
    app, host, _ = components
    started, finish = Event(), Event()
    requested, published = [], []
    host.plugin_update_available.connect(lambda *args: published.append(args))
    monkeypatch.setattr(host.installer, "list_installed", lambda: [
        {"id": key, "active": {"manifest": {"update_url": "https://example.org"}}}
        for key in ("first", "second")
    ])

    def check_update(plugin_id):
        requested.append(plugin_id)
        started.set()
        finish.wait(5)
        return {"update_available": True, "latest_version": "2.0"}

    monkeypatch.setattr(host.installer, "check_update", check_update)
    assert host.check_updates_async()
    try:
        assert started.wait(3)
        assert not host.check_updates_async()
        host.close()
    finally:
        finish.set()
        host._update_thread.join(3)
    app.processEvents()
    assert not host._update_thread.is_alive()
    assert requested == ["first"]
    assert not published
    assert not host.check_updates_async()


def test_close_continues_after_one_managed_worker_fails(components, monkeypatch, caplog):
    app, host, bridge = components
    assert bridge.connect()
    first, second = object(), object()
    host._processes.update(first=first, second=second)
    stopped, reaped = [], []

    def stop(plugin_id, *, reason):
        assert reason == "application_shutdown"
        stopped.append(plugin_id)
        if plugin_id == "first":
            raise OSError("cleanup failed")
        host._processes.pop(plugin_id)

    def reap(process):
        reaped.append(process)
        host._processes.pop("first")

    monkeypatch.setattr(host, "stop_plugin", stop)
    monkeypatch.setattr("plugin_system.supervisor.reap_worker", reap)
    host.close()
    host.close()
    bridge.close()
    drain(app, host, bridge)
    assert stopped == ["first", "second"]
    assert reaped == [first]
    assert "Failed to stop managed plugin first" in caplog.text
    assert "BANDORI_PLUGIN_COMPONENT_TOKEN" not in os.environ
    assert "BANDORI_PLUGIN_RPC_NAME" not in os.environ
