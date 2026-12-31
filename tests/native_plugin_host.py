"""Subprocess fixture for the production Rust plugin supervisor and worker RPC."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
from PySide6.QtCore import QCoreApplication

from bandori_core import _pet_plugin as backend
from bandori_core.app_info import APP_VERSION
from plugin_system.bridge import PluginComponentBridge
from plugin_system.paths import PluginPaths, PluginStateStore
from plugin_system.protocol import RpcRemoteError

ROOT = Path(__file__).resolve().parents[1]
TARGET = Path(os.environ.get("CARGO_TARGET_DIR") or ROOT / "native/pet_backend/target").resolve()
SUFFIX = ".exe" if os.name == "nt" else ""


def binary(name: str) -> Path:
    # CI's build_test_artifacts builds debug. Never silently pick stale
    # release workers from a prior local package build when both exist.
    requested = os.environ.get("BANDORI_PLUGIN_TEST_PROFILE")
    if requested not in (None, "release", "debug"):
        raise ValueError("BANDORI_PLUGIN_TEST_PROFILE must be debug or release")
    for profile in (requested,) if requested else ("debug", "release"):
        target = TARGET / profile / (name + SUFFIX)
        if target.is_file():
            return target
    raise AssertionError(f"Build the Rust plugin test host and workers before running tests: {name}")


def wait_until(predicate, *, timeout: float = 8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if QCoreApplication.instance():
            QCoreApplication.processEvents()
        value = predicate()
        if value:
            return value
        time.sleep(0.015)
    raise AssertionError("Plugin operation did not finish before its deadline")


class NativeHost:
    """The test process owns no routing state or grants, only a trusted runtime pipe."""

    def __init__(self, paths: PluginPaths, *, safe_mode=False, config=None, script=None):
        self.paths = paths
        self.state = PluginStateStore(paths)
        self._before = {}
        self._queue = queue.Queue(maxsize=2)
        self._closed = False
        setup = {
            "home": str(paths.root),
            "app_version": APP_VERSION,
            "safe_mode": safe_mode,
            "config": config or {},
            "wasm": str(binary("bandori-wasm-worker")),
            "lua": str(binary("bandori-lua-worker")),
            "python": os.environ.get("BANDORI_TEST_WORKER_PYTHON") or sys.executable,
            "script": str(script or ROOT / "plugin_worker.py"),
        }
        (paths.root / ".plugin-host-test").touch()
        self.process = subprocess.Popen(
            [binary("examples/plugin_test_host")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=paths.root,
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        try:
            env = self._exchange(setup)
            for key in ("BANDORI_PLUGIN_RPC_NAME", "BANDORI_PLUGIN_COMPONENT_TOKEN"):
                self._before[key] = os.environ.get(key)
                os.environ[key] = env[key]
            self.component_token = env["BANDORI_PLUGIN_COMPONENT_TOKEN"]
            self.admin("status")
        except BaseException:
            self.close()
            raise

    def _read(self):
        for line in self.process.stdout:
            self._queue.put(line)
        self._queue.put(None)

    def _exchange(self, payload, timeout=8):
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        try:
            line = self._queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise AssertionError("Rust plugin test host timed out") from exc
        if not line:
            raise AssertionError(f"Rust plugin test host exited: {self.process.poll()}")
        return json.loads(line)

    def request(self, method, params=None, timeout_ms=30_000):
        reply = self._exchange(
            {"method": method, "params": params or {}, "timeout_ms": timeout_ms},
            timeout=timeout_ms / 1000 + 3,
        )
        if "error" in reply:
            raise RpcRemoteError(**reply["error"])
        return reply["result"]

    def history(self, method):
        return [data for name, data in self.request("history") if name == method]

    def admin(self, operation, **params):
        return self.request(f"component.plugins.{operation}", params)

    def install(self, path, *, enable=True):
        preview = self.admin("stage_local", path=str(path))
        if preview["report"]["blocked"]:
            raise AssertionError(preview["report"]["findings"])
        self.admin("commit", token=preview["token"], enable=enable)
        return preview["manifest"]["id"]

    def set_enabled(self, plugin_id, enabled):
        return self.admin("set_enabled", plugin_id=plugin_id, enabled=enabled)

    def wait_ready(self, plugin_id):
        def ready():
            worker = self.admin("status").get(plugin_id)
            return worker["pid"] if worker and worker["ready"] else None
        return wait_until(ready)

    def wait_fault(self, plugin_id, count=1, *, timeout=8):
        def failed():
            return plugin_id not in self.admin("status") and len(self.history("plugin.fault")) >= count
        wait_until(failed, timeout=timeout)

    @contextmanager
    def settings_transport(self, plugin_id="org.test.settings"):
        """Connect a trusted settings contribution from a temporary state file."""
        self.state.set_plugin(plugin_id, {
            "execution": "native", "enabled": True, "active_version": "1.0",
            "versions": {"1.0": {"manifest": {"entrypoints": {"settings": "settings.py"}}}},
        })
        bridge = PluginComponentBridge("settings")
        try:
            assert bridge.connect()
            yield bridge.native_transport(plugin_id)
        finally:
            bridge.close()
            self.state.mutate(lambda state: state["plugins"].pop(plugin_id))

    def storage_path(self, plugin_id):
        return self.paths.data / plugin_id / "storage.json"

    def read_storage(self, plugin_id):
        return backend.read_storage(self.paths.data, plugin_id)

    def dispatch_event(self, event, payload):
        return self.request("component.event.dispatch", {"event": event, "payload": payload})

    def notify_event(self, event, payload):
        self.request("component.event.notify", {"event": event, "payload": payload})

    def children(self):
        return psutil.Process(self.process.pid).children(recursive=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self, *, abrupt=False):
        if self._closed:
            return
        self._closed = True
        for key, value in self._before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        children = self.children() if self.process.poll() is None else []
        try:
            if abrupt:
                assert self.process.poll() is None and children
                self.process.kill()
            self.process.stdin.close()
            code = self.process.wait(timeout=6)
            if abrupt:
                assert code != 0
            else:
                assert code == 0
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=3)
            self._reader.join(timeout=2)
            self.process.stdout.close()
            _, alive = psutil.wait_procs(children, timeout=2)
            for child in alive:
                child.kill()
            assert not alive, "Orphaned plugin workers"
            assert not self._reader.is_alive()
