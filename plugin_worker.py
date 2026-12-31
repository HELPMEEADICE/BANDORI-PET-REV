from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path

from bandori_core.process_utils import configure_debug_logging, install_parent_death_watch

configure_debug_logging()

import psutil
from PySide6.QtCore import QCoreApplication, QTimer

from plugin_system.models import PluginManifest
from plugin_system.protocol import connect_local_peer
from plugin_system.worker_runtime import ManagedPluginRuntime


MAX_WORKER_RSS = 256 * 1024 * 1024


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BandoriPet Python plugin worker")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plugin-id")
    mode.add_argument("--inspect-python", type=Path, nargs=3, metavar=("ROOT", "REQUEST", "REPLY"))
    mode.add_argument("--native-component", choices=("main", "pet", "chat", "radial"))
    parser.add_argument("--plugin-root")
    args = parser.parse_args()
    if args.plugin_id and not args.plugin_root:
        parser.error("A managed worker requires --plugin-root")
    return args


def main() -> int:
    args = _arguments()
    if args.inspect_python:
        from plugin_system.scanner import inspect_python_sources
        inspect_python_sources(*args.inspect_python)
        return 0
    if args.native_component:
        from plugin_system.native_component import run_component
        return run_component(args.native_component)
    root = Path(args.plugin_root).resolve()
    manifest = PluginManifest.from_bytes((root / "plugin.json").read_bytes())
    if manifest.id != args.plugin_id or manifest.execution != "managed" or manifest.language != "python":
        raise RuntimeError("Plugin worker identity or execution mode does not match its manifest")
    server_name = os.environ.get("BANDORI_PLUGIN_RPC_NAME", "").strip()
    token = os.environ.get("BANDORI_PLUGIN_RPC_TOKEN", "").strip()
    if not server_name or not token:
        raise RuntimeError("Plugin worker RPC environment is incomplete")

    app = QCoreApplication(sys.argv)
    install_parent_death_watch(app)
    peer = connect_local_peer(server_name, parent=app)
    runtime = ManagedPluginRuntime(root, manifest, peer)

    def invoke(params):
        if not isinstance(params, dict):
            raise ValueError("callback.invoke parameters must be an object")
        return runtime.invoke_callback(
            str(params.get("callback_id", "")),
            params.get("payload"),
        )

    def invoke_notification(params):
        try:
            invoke(params)
        except Exception as exc:
            peer.notify("plugin.fault", {
                "kind": "notification",
                "message": str(exc),
                "traceback": traceback.format_exc(),
            })

    def shutdown(params):
        reason = str(params.get("reason", "shutdown") if isinstance(params, dict) else "shutdown")
        runtime.deactivate(reason)
        QTimer.singleShot(0, app.quit)
        return {"ok": True}

    peer.register_handler("callback.invoke", invoke)
    peer.register_handler("callback.notify", invoke_notification)
    peer.register_handler("plugin.shutdown", shutdown)
    peer.register_handler("plugin.ping", lambda _params: {"ok": True})
    peer.disconnected.connect(app.quit)

    # Acquire monitoring resources before the guest installs its file audit
    # hook. On Linux psutil would otherwise reopen /proc on every tick.
    process = psutil.Process()
    statm = open("/proc/self/statm", "rb", buffering=0) if sys.platform.startswith("linux") else None
    page_size = os.sysconf("SC_PAGE_SIZE") if statm else 0
    rss_failures = 0
    monitor_failures = 0
    monitor = QTimer(app)
    monitor.setInterval(2000)

    def monitor_resources():
        nonlocal rss_failures, monitor_failures
        try:
            if statm:
                statm.seek(0)
                rss = int(statm.read(256).split()[1]) * page_size
            else:
                rss = process.memory_info().rss
        except (psutil.Error, OSError, IndexError, ValueError):
            monitor_failures += 1
            if monitor_failures < 3:
                return
            message = "Worker memory accounting is unavailable"
        else:
            monitor_failures = 0
            rss_failures = rss_failures + 1 if rss > MAX_WORKER_RSS else 0
            if rss_failures < 3:
                return
            message = f"Worker RSS exceeded {MAX_WORKER_RSS} bytes"
        monitor.stop()
        try:
            peer.notify("plugin.fault", {"kind": "resource_limit", "message": message})
            runtime.deactivate("resource_limit")
        finally:
            app.exit(77)

    monitor.timeout.connect(monitor_resources)

    def start_plugin():
        try:
            peer.call("auth", {
                "role": "plugin",
                "plugin_id": manifest.id,
                "token": token,
            }, timeout_ms=5000)
            runtime.activate()
            peer.notify("plugin.ready", {
                "plugin_id": manifest.id,
                "language": manifest.language,
            })
            monitor.start()
        except Exception as exc:
            try:
                peer.notify("plugin.fault", {
                    "kind": "startup",
                    "message": str(exc),
                    "traceback": traceback.format_exc(),
                })
            except Exception:
                pass
            app.exit(70)

    QTimer.singleShot(0, start_plugin)
    try:
        return app.exec()
    finally:
        if statm:
            statm.close()


if __name__ == "__main__":
    raise SystemExit(main())
