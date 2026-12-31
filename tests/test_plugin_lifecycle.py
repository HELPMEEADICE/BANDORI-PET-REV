"""Qt object ownership, authentication and children of the real Rust host."""
import json
import os
import time

import psutil
import pytest
from PySide6.QtCore import QEvent
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from plugin_system.bridge import PluginComponentBridge
from plugin_system.paths import plugin_paths
from plugin_system.protocol import RpcPeer, RpcRemoteError
from tests.native_plugin_host import NativeHost, ROOT, wait_until


@pytest.fixture
def components(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.delenv("BANDORI_PLUGIN_RPC_NAME", raising=False)
    monkeypatch.delenv("BANDORI_PLUGIN_COMPONENT_TOKEN", raising=False)
    host = NativeHost(plugin_paths(tmp_path / "home"))
    bridge = PluginComponentBridge("settings")
    try:
        yield app, host, bridge
    finally:
        bridge.close()
        host.close()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def drain(app, host, bridge):
    # Explicitly drain DeferredDelete when no outer app.exec() is running.
    for _ in range(100):
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if bridge.peer is None and (host.process.poll() is not None or not host.admin("diagnostics")["peers"]):
            break
        QTest.qWait(5)
    assert not bridge.findChildren(RpcPeer)
    assert not bridge.findChildren(QLocalSocket)
    if host.process.poll() is None:
        assert not host.admin("diagnostics")["peers"]


def package(path, plugin_id, source):
    path.mkdir()
    (path / "plugin.json").write_text(json.dumps({
        "schema_version": 1, "id": plugin_id, "name": "Lifecycle", "version": "1.0",
        "api": ">=1", "app": ">=1", "language": "python", "entrypoints": {"worker": "main.py"},
        "permissions": {"events": {"intercept": ["test.before"], "observe": ["app.shutdown"]}},
    }), encoding="utf-8")
    (path / "main.py").write_text(source, encoding="utf-8")
    return path


def test_inspector_and_worker_only_receive_their_own_environment(tmp_path, monkeypatch):
    private = ("BANDORI_HOST_TEST_VALUE", "PLUGIN_TEST_SECRET_ACCESS_KEY",
               "PLUGIN_TEST_CONNECTION_STRING", "PLUGIN_TEST_BEARER", "PYTHON_TEST_FIELD")
    for name in private:
        monkeypatch.setenv(name, "synthetic-fixture")
    probe = tmp_path / "environment_probe.py"
    probe.write_text(f"""
import json, os, runpy, sys
from pathlib import Path
mode = "inspect" if "--inspect-python" in sys.argv else "worker"
sample = {{
    "isolated": all(name not in os.environ for name in {private!r}),
    "rpc": bool(os.environ.get("BANDORI_PLUGIN_RPC_TOKEN")),
    "component": bool(os.environ.get("BANDORI_PLUGIN_COMPONENT_TOKEN")),
    "user_site_disabled": os.environ.get("PYTHONNOUSERSITE") == "1",
}}
Path(__file__).with_name(mode + ".json").write_text(json.dumps(sample), encoding="utf-8")
sys.path.insert(0, {str(ROOT)!r})
runpy.run_path({str(ROOT / "plugin_worker.py")!r}, run_name="__main__")
""", encoding="utf-8")
    with NativeHost(plugin_paths(tmp_path / "home"), script=probe) as host:
        plugin = package(tmp_path / "plugin", "org.test.environment", "def activate(ctx): pass")
        host.wait_ready(host.install(plugin))
        for mode in ("inspect", "worker"):
            result = json.loads((tmp_path / f"{mode}.json").read_text(encoding="utf-8"))
            assert result == {"isolated": True, "rpc": mode == "worker",
                              "component": False, "user_site_disabled": True}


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
    host.close()
    drain(app, host, bridge)
    assert bridge._connect_timer.isActive()


def test_close_during_handshake_cancels_pending_connection(components, monkeypatch):
    app, host, bridge = components
    reentrant = []
    call = RpcPeer.call

    def close_during_auth(peer, method, params, **kwargs):
        result = call(peer, method, params, **kwargs)
        if method == "auth":
            reentrant.append(bridge.connect())
            bridge.close()
        return result

    monkeypatch.setattr(RpcPeer, "call", close_during_auth)
    assert not bridge.connect()
    assert reentrant == [False]
    drain(app, host, bridge)
    assert not bridge._connect_timer.isActive()
    monkeypatch.setattr(RpcPeer, "call", call)
    assert bridge.connect()


def test_close_during_update_stops_follow_up_work(components, tmp_path):
    _, host, bridge = components
    root = package(tmp_path / "version", "org.test.update", "def activate(ctx): pass")
    preview = bridge.plugin_admin("stage_local", {"path": str(root)})
    assert preview["manifest"]["id"] == "org.test.update"
    assert host.admin("diagnostics")["previews"] == 1
    # A staged update, unlike an installed package, is owned by this host.
    host.close()
    assert not any(host.paths.staging.iterdir())
    with NativeHost(host.paths) as replacement:
        with pytest.raises(RpcRemoteError) as expired:
            replacement.admin("commit", token=preview["token"], enable=True)
        assert expired.value.code == "invalid_params"
        assert not replacement.admin("list")
        assert not replacement.children()


def test_close_continues_after_one_managed_worker_fails(components, tmp_path):
    app, host, bridge = components
    assert bridge.connect()
    for name, action in [("first", "while True: pass"), ("second", "context.storage.set('reason', reason)")]:
        root = package(tmp_path / name, f"org.test.{name}", f"""
def activate(ctx):
    global context
    context = ctx
    ctx.events.on("app.shutdown", lambda payload: ctx.storage.set("shutdown", True))
def deactivate(reason):
    {action}
""")
        host.wait_ready(host.install(root))
    children = host.children()
    start = time.monotonic()
    host.close()
    host.close()
    assert time.monotonic() - start < 5
    bridge.close()
    drain(app, host, bridge)
    assert not any(child.is_running() for child in children)
    assert host.read_storage("org.test.second") == {"reason": "application_shutdown", "shutdown": True}
    assert "BANDORI_PLUGIN_COMPONENT_TOKEN" not in os.environ
    assert "BANDORI_PLUGIN_RPC_NAME" not in os.environ


def test_slow_callback_is_killed_and_reload_replaces_the_lease(components, tmp_path):
    _, host, bridge = components
    root = package(tmp_path / "slow", "org.test.slow", """
def activate(ctx):
    def slow(data):
        while True: pass
    ctx.events.on("test.before", slow)
""")
    plugin_id = host.install(root)
    old = host.wait_ready(plugin_id)
    result = bridge.dispatch_event("test.before", {})
    assert result["errors"] == [{"plugin_id": plugin_id, "error": "timeout"}]
    host.wait_fault(plugin_id)
    assert not bridge.has_event_subscribers("test.before")
    host.admin("reload", plugin_id=plugin_id)
    assert host.wait_ready(plugin_id) != old


def test_circuit_breaker_stops_three_crashes(components, tmp_path):
    _, host, _ = components
    root = package(tmp_path / "crash", "org.test.crash", "def activate(ctx): pass")
    plugin_id = host.install(root)
    for count in (1, 2, 3):
        pid = host.wait_ready(plugin_id)
        children = host.children()
        assert pid in [child.pid for child in children]
        psutil.Process(pid).kill()
        host.wait_fault(plugin_id, count)
        wait_until(lambda: not any(child.is_running() for child in children))
        if count < 3:
            host.admin("reload", plugin_id=plugin_id)
    state = host.state.plugin(plugin_id)
    assert len(state["faults"]) == 3 and not state["enabled"]
    assert state["disabled_reason"] == "circuit_breaker"
    host.admin("reload", plugin_id=plugin_id)
    assert not host.children()


def test_abrupt_owner_death_reaps_python_and_lua_and_allows_reconnect(components, tmp_path):
    app, host, bridge = components
    assert bridge.connect()
    python_id = host.install(package(tmp_path / "py", "org.test.peer", "def activate(ctx): pass"))
    lua_id = host.install(ROOT / "examples/plugins/lua_managed")
    pids = {host.wait_ready(python_id), host.wait_ready(lua_id)}
    workers = host.children()
    assert len(pids) == 2 and pids.issubset({process.pid for process in workers})
    host.close(abrupt=True)
    drain(app, host, bridge)
    assert bridge._connect_timer.isActive()
    assert not any(process.is_running() for process in workers)
    with NativeHost(host.paths) as replacement:
        assert bridge.connect()
        for identity in (python_id, lua_id):
            assert replacement.wait_ready(identity) not in pids
        assert replacement.admin("diagnostics")["peers"] == 3
        bridge.close()


def test_activation_deadline_reaps_stuck_worker(components, tmp_path):
    _, host, _ = components
    root = package(tmp_path / "timeout", "org.test.timeout", "def activate(ctx):\n    while True: pass\n")
    plugin_id = host.install(root)
    wait_until(lambda: host.children())
    host.wait_fault(plugin_id, timeout=15)
    assert "timed out" in host.state.plugin(plugin_id)["last_fault"]
    assert not host.children()


def test_component_identity_cannot_manage_another_plugin(components):
    _, host, _ = components
    bridge = PluginComponentBridge("chat")
    try:
        assert bridge.connect()
        with pytest.raises(RpcRemoteError) as denied:
            bridge.plugin_admin("list")
        assert denied.value.code == "unauthorized"
        with pytest.raises(RpcRemoteError) as denied:
            bridge.native_transport("org.test.missing").call("storage.get", {"key": "unknown"})
        assert denied.value.code == "unauthorized"
        assert not host.storage_path("org.test.missing").exists()
        with pytest.raises(RpcRemoteError) as denied:
            bridge.call("component.native.operation", {"operation": "native.ipc"})
        assert denied.value.code == "unauthorized"
        assert not host.history("native.ipc")
    finally:
        bridge.close()


def test_preview_is_owned_by_the_settings_connection_and_removed_on_close(components, tmp_path):
    _, host, owner = components
    root = package(tmp_path / "stage", "org.test.preview", "def activate(ctx): pass")
    preview = owner.plugin_admin("stage_local", {"path": str(root)})
    other = PluginComponentBridge("settings")
    try:
        assert other.connect()
        for operation in ("commit", "cancel"):
            with pytest.raises(RpcRemoteError) as denied:
                other.plugin_admin(operation, {"token": preview["token"], "enable": True})
            assert denied.value.code == "unauthorized"
        assert host.admin("diagnostics")["previews"] == 1
        assert not host.admin("list")
        owner.close()
        wait_until(lambda: host.admin("diagnostics")["previews"] == 0)
        assert not any(host.paths.staging.iterdir())
    finally:
        other.close()


def test_idle_settings_does_not_revoke_chat_revision(components):
    _, host, bridge = components
    before = host.request("chat.snapshot")["revision"]
    assert bridge.connect()
    bridge.close()
    wait_until(lambda: not host.admin("diagnostics")["peers"])
    assert host.request("chat.snapshot")["revision"] == before


def test_stalled_fire_and_forget_notification_is_reaped(components, tmp_path):
    _, host, _ = components
    root = package(tmp_path / "notify", "org.test.notify", """
def activate(ctx):
    def slow(_):
        ctx.storage.set("started", True)
        while True: pass
    ctx.events.on("test.before", slow)
""")
    plugin_id = host.install(root)
    host.wait_ready(plugin_id)
    host.notify_event("test.before", {})
    wait_until(lambda: host.read_storage(plugin_id).get("started"))
    host.wait_fault(plugin_id, timeout=15)
    assert not host.children()
