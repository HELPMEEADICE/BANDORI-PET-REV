import argparse
import json
import os
import sys
import threading

# Fluent's image helpers import NumPy/SciPy. Small UI operations do not need
# their large default BLAS thread pools; configure them before bootstrap imports.
for _thread_env in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_thread_env, "1")

from bandori_core.process_utils import (
    app_icon_path,
    bootstrap_app,
    ensure_taskbar_icon_identity,
    install_parent_death_watch,
    set_windows_app_user_model_id,
)

BASE_DIR, _STARTUP_CONFIG = bootstrap_app()

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from bandori_core.i18n_manager import detect_system_language, set_language
from bandori_models.model_manager import ModelManager
from settings_window import SettingsWindow
from bandori_core.app_theme import apply_app_theme
from bandori_core.app_info import APP_NAME
from bandori_live2d.live2d_surface_format import configure_live2d_surface_format
from bandori_platform.gpu_acceleration import configure_qt_gpu_acceleration
from bandori_core.ipc_bus import (
    attach_main_ipc_queues,
    start_ipc_heartbeat,
)
from bandori_core.settings_bus import deliver_screen_reply, read_settings_replies, SettingsSender
from bandori_core.shared_memory_ipc import (
    decode_ipc_envelope,
    make_peer_id,
)


class _ReplyPipe(QObject):
    line = Signal(str)
    event = Signal(str, object)
    disconnected = Signal()


def _parse_args():
    parser = argparse.ArgumentParser(description="Run the settings window in an isolated process.")
    parser.add_argument("--character", default="")
    parser.add_argument("--costume", default="")
    parser.add_argument("--fps", type=int, default=120)
    parser.add_argument("--opacity", type=float, default=1.0)
    parser.add_argument("--vsync", choices=("0", "1"), default="1")
    parser.add_argument("--show-launch", choices=("0", "1"), default="0")
    parser.add_argument("--start-on-costumes", choices=("0", "1"), default="0")
    parser.add_argument("--first-run-wizard", choices=("0", "1"), default="0")
    parser.add_argument("--peer-id", help="IPC sender assigned by the owning main process")
    parser.add_argument("--receipt-stdin", action="store_true")
    return parser.parse_args()


def _apply_app_icon(app: QApplication) -> None:
    icon_path = app_icon_path()
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))


def main():
    os.chdir(BASE_DIR)
    args = _parse_args()

    cfg = _STARTUP_CONFIG
    set_language(cfg.get("language", "") or detect_system_language())

    configure_qt_gpu_acceleration(QApplication, Qt, cfg)
    configure_live2d_surface_format(cfg.get("vsync", True))

    app_user_model_id = f"{APP_NAME}.Settings"
    if not ensure_taskbar_icon_identity(app_user_model_id, "BandoriPet Settings", BASE_DIR):
        app_user_model_id = APP_NAME
    set_windows_app_user_model_id(app_user_model_id)

    app = QApplication(sys.argv)
    from wayland.environment import verify_native_wayland_qpa

    verify_native_wayland_qpa(app)
    install_parent_death_watch(app)

    import bandori_platform.macos_patch as macos_patch
    macos_patch.hide_dock_icon_if_needed()
    app.setApplicationName(f"{APP_NAME}Settings")
    app.setOrganizationName(APP_NAME)
    app.setQuitOnLastWindowClosed(True)
    _apply_app_icon(app)

    apply_app_theme(cfg.get("dark_theme", False))

    ipc_peer_id = args.peer_id or make_peer_id("settings")
    ipc = {"inbound": None, "reliable_inbound": None, "broadcast": None, "control": None}
    sender = SettingsSender(ipc, ipc_peer_id, relaunch=args.show_launch == "0")
    send_ipc_line = sender.send

    mgr = ModelManager()
    window = SettingsWindow(
        mgr,
        current_char=args.character,
        current_costume=args.costume,
        current_fps=args.fps,
        current_opacity=args.opacity,
        show_launch=args.show_launch == "1",
        start_on_costumes=args.start_on_costumes == "1",
        first_run_wizard=args.first_run_wizard == "1",
        config_manager=cfg,
        vsync=args.vsync == "1",
        keep_alive_on_close=False,
    )
    client = None
    if args.receipt_stdin and os.environ.get("BANDORI_RUNTIME_API") == "1":
        from bandori_core.runtime_client import RuntimeClient
        pipe = _ReplyPipe(app)
        # Keep protocol bytes separate from print() calls in settings and plugins.
        output = os.fdopen(os.dup(1), "wb")
        sys.stdout = sys.stderr
        client = RuntimeClient(output, pipe.line.emit, event=pipe.event.emit, disconnected=pipe.disconnected.emit)

        def send_command(line):
            command, _, body = line.partition("\t")
            if command in {"SETTINGS", "MODEL", "EXIT", "LAUNCH", "SCREEN_SETTINGS_QUERY"}:
                return client.send_command(command, body)
            return sender.send(line)

        send_ipc_line = send_command
        window._runtime_client = client
        timer = QTimer(app)
        timer.setInterval(500)
        timer.timeout.connect(client.expire)
        timer.start()
        from shiboken6 import isValid
        pipe.line.connect(lambda line: isValid(window) and deliver_screen_reply(window, line),
                          Qt.ConnectionType.QueuedConnection)
        pipe.event.connect(lambda name, data: window.apply_remote_settings(data.get("changes"))
                           if isValid(window) and name == "configuration.changed" and isinstance(data, dict) else None,
                           Qt.ConnectionType.QueuedConnection)
        pipe.disconnected.connect(app.quit, Qt.ConnectionType.QueuedConnection)
        client.request("runtime.subscribe", {"topics": ["configuration.changed"]})
        client.start()
        send_ipc_line("SCREEN_SETTINGS_QUERY\tstatus")
    elif args.receipt_stdin:
        pipe = _ReplyPipe(app)
        pipe.line.connect(lambda line: deliver_screen_reply(window, line), Qt.ConnectionType.QueuedConnection)
        threading.Thread(target=read_settings_replies, args=(0, pipe.line.emit), daemon=True).start()
        send_ipc_line("SCREEN_SETTINGS_QUERY\tstatus")

    from settings_window.transactions import ConfigWriter
    writer = ConfigWriter(window, cfg, client)
    window._config_writer = writer
    window.connect_ipc_output(send_ipc_line)
    from plugin_system.bridge import PluginComponentBridge
    from plugin_system.native import NativePluginLoader

    plugin_bridge = PluginComponentBridge("settings", app)
    window._plugin_bridge = plugin_bridge
    plugin_bridge.contributions_changed.connect(
        lambda: getattr(window, "_refresh_plugin_declared_ui", lambda: None)()
    )
    plugin_bridge.register_service("settings.info", lambda _payload: {
        "visible": window.isVisible(),
        "character": args.character,
        "costume": args.costume,
    }, permission="ui.settings")
    plugin_bridge.connect()

    native_plugin_loader = NativePluginLoader(
        "settings",
        transport_factory=plugin_bridge.native_transport,
        application=app,
        controller=window,
        window=window,
        objects={"model_manager": mgr, "config": cfg},
    )
    window._native_plugin_loader = native_plugin_loader
    native_plugin_loader.load_all()

    def bring_window_to_front():
        window.showNormal()
        window.raise_()
        window.activateWindow()
        macos_patch.activate_app_ignoring_other_apps()

    def poll_ipc_messages():
        if not attach_main_ipc_queues(ipc):
            return False
        sender.flush()
        # Every settings UI command uses the control lane. Reading main-out
        # here would materialize every pet movement and mouth pose in Python.
        raw_lines = ipc["control"].read_available(max_messages=200)
        for raw_line in raw_lines:
            envelope = decode_ipc_envelope(raw_line)
            if envelope.exclude_peer_id == ipc_peer_id:
                continue
            line = envelope.line
            if line.startswith("SETTINGS\t"):
                if client is not None:
                    # Managed settings receives ordered invalidations on the owner pipe.
                    continue
                try:
                    payload = json.loads(line.split("\t", 1)[1])
                except Exception:
                    continue
                window.apply_remote_settings(payload)
            elif deliver_screen_reply(window, line):
                continue
            elif line.startswith("SHOW_COSTUMES"):
                parts = line.split("\t", 1)
                character = parts[1].strip() if len(parts) == 2 else ""
                window.show_costume_picker(character)
                bring_window_to_front()
            elif line == "FOCUS_SETTINGS":
                bring_window_to_front()
            elif line in ("SHUTDOWN", "CLOSE_SETTINGS"):
                for timer in ipc_timers:
                    timer.stop()
                def close_for_shutdown():
                    window._keep_alive_on_close = False
                    window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
                    window.destroyed.connect(lambda *_: app.quit())
                    window.close()

                QTimer.singleShot(0, close_for_shutdown)
                return True
        return bool(raw_lines)

    def send_ipc_heartbeat():
        send_ipc_line("REGISTER\tSETTINGS")

    ipc_timers = start_ipc_heartbeat(app, send_ipc_heartbeat, poll_ipc_messages)
    app.aboutToQuit.connect(lambda: [q.close() for q in ipc.values() if q is not None])
    app.aboutToQuit.connect(native_plugin_loader.close)
    app.aboutToQuit.connect(plugin_bridge.close)
    window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

    screen = app.primaryScreen()
    if screen:
        geo = screen.availableGeometry()
        window.move(
            geo.left() + (geo.width() - window.width()) // 2,
            geo.top() + (geo.height() - window.height()) // 2,
        )

    window.show()
    if sys.platform == "darwin":
        for delay in (0, 150, 500, 1200):
            QTimer.singleShot(delay, bring_window_to_front)
    else:
        bring_window_to_front()
    try:
        return app.exec()
    finally:
        writer.close()
        if client is not None:
            client.close()
            output.close()


if __name__ == "__main__":
    sys.exit(main())
