import sys
import json
import signal
import threading
import os
import time
import uuid

from bandori_core.process_utils import (
    bootstrap_app,
    clamp_int,
    cleanup_stale_runtime_locks,
    ensure_windows_app_user_model_shortcut,
    ipc_server_name,
    process_program_and_args,
    set_windows_app_user_model_id,
)
from bandori_core.app_info import APP_NAME, APP_VERSION

BASE_DIR, _STARTUP_CONFIG = bootstrap_app()
from bandori_core.config_manager import DEFAULTS
APP_AUMID = APP_NAME

from PySide6.QtCore import Qt, QObject, QProcess, QTimer, Signal
from PySide6.QtGui import QAction, QPixmapCache
from shiboken6 import isValid
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon, QWidget

from bandori_models.model_manager import ModelManager
from bandori_models.outfit_description_config import (
    OUTFIT_DESCRIPTIONS_KEY,
    normalize_outfit_descriptions,
    outfit_description_key,
)
from bandori_core.i18n_manager import set_language, detect_system_language, tr as _tr
from bandori_core.app_theme import apply_app_theme
from bandori_live2d.live2d_quality import clamp_moc3_visible_height
from bandori_services.onebot_message import onebot_event_mentions_self
from bandori_ui.tray_utils import keep_tray_icon_visible, load_tray_icon, tray_can_notify
from bandori_platform.gpu_acceleration import configure_qt_gpu_acceleration
from bandori_core.ipc_bus import (
    AdaptivePollInterval,
    MAIN_CONTROL_FALLBACK_SLOT_COUNTS,
    MAIN_CONTROL_SLOT_COUNT,
    MAIN_IPC_SLOT_SIZE,
    MAIN_RELIABLE_INBOUND_FALLBACK_SLOT_COUNTS,
    MAIN_RELIABLE_INBOUND_SLOT_COUNT,
    ipc_broadcast_queue_key,
    ipc_control_queue_key,
    ipc_inbound_queue_key,
    ipc_reliable_inbound_queue_key,
    is_reliable_ipc_line,
    pet_characters_without_active_peers,
)
from bandori_core.shared_memory_ipc import (
    SharedMemoryLineQueue,
    coalesce_latest_peer_positions,
    decode_ipc_envelope,
    encode_ipc_envelope,
    make_peer_id,
)


class AiEventBridge(QObject):
    line_received = Signal(str)
    delivery_requested = Signal(str, object)


class MainRuntimeController(QObject):
    """Stable, deliberately small facade exposed to native main-process plugins.

    The application historically builds most of its runtime from closures in
    ``main``.  Keeping those implementation details private while binding the
    supported operations here gives plugins a durable host object and lets the
    internals continue to evolve independently.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._operations = {}

    def bind(self, **operations):
        self._operations.update({key: value for key, value in operations.items() if callable(value)})

    def call(self, operation, *args, **kwargs):
        handler = self._operations.get(str(operation))
        if handler is None:
            raise KeyError(f"Unknown main runtime operation: {operation}")
        return handler(*args, **kwargs)

    def operations(self):
        return tuple(sorted(self._operations))


def main():
    os.environ["BANDORI_PET_MAIN_PID"] = str(os.getpid())

    safe_mode = "--safe-mode" in sys.argv or os.environ.get("BANDORI_PLUGIN_SAFE_MODE", "") == "1"
    if "--safe-mode" in sys.argv:
        sys.argv.remove("--safe-mode")
    if safe_mode:
        os.environ["BANDORI_PLUGIN_SAFE_MODE"] = "1"

    def refresh_ipc_session_name():
        os.environ.pop("BANDORI_PET_IPC_SERVER_NAME", None)
        os.environ["BANDORI_PET_IPC_SERVER_NAME"] = (
            f"{ipc_server_name()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )

    if not os.environ.get("BANDORI_PET_IPC_SERVER_NAME", "").strip():
        refresh_ipc_session_name()

    cfg = _STARTUP_CONFIG

    lang = cfg.get("language", "")
    if not lang:
        lang = detect_system_language()
    set_language(lang)

    configure_qt_gpu_acceleration(QApplication, Qt, cfg)
    icon_path = os.path.join(BASE_DIR, "logo.ico")
    ensure_windows_app_user_model_shortcut(APP_AUMID, APP_NAME, icon_path)
    set_windows_app_user_model_id(APP_AUMID)

    app = QApplication(sys.argv)
    from wayland.environment import verify_native_wayland_qpa

    if verify_native_wayland_qpa(app):
        from bandori_core.app_info import WAYLAND_APP_ID

        app.setDesktopFileName(WAYLAND_APP_ID)
    QPixmapCache.setCacheLimit(1024)

    import bandori_platform.macos_patch as macos_patch
    macos_patch.hide_dock_icon_if_needed()
    app.setWindowIcon(load_tray_icon())
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    from plugin_system.native import NativePluginLoader
    from plugin_system.supervisor import PluginSupervisor

    runtime_controller = MainRuntimeController(app)
    plugin_supervisor = PluginSupervisor(app, safe_mode=safe_mode)

    apply_app_theme(cfg.get("dark_theme", False), include_fluent=False)

    from wayland.environment import detect_compositor, is_wayland_session
    from wayland.types import HYPRLAND_POINTER_CONSENT_KEY

    if (
        is_wayland_session()
        and detect_compositor() == "hyprland"
        and cfg.get(HYPRLAND_POINTER_CONSENT_KEY, None) is None
    ):
        reply = QMessageBox.question(
            None,
            _tr(
                "Wayland.hyprland_pointer_title",
                default="允许 Wayland 全局鼠标跟踪",
            ),
            _tr(
                "Wayland.hyprland_pointer_prompt",
                default=(
                    "为了让模型头部在 Hyprland 下看向窗口外的鼠标，"
                    "BandoriPet 将在桌宠可见且头部跟踪开启时读取 "
                    "Hyprland cursorpos，最高 60 Hz。是否允许？"
                ),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        cfg.set(
            HYPRLAND_POINTER_CONSENT_KEY,
            reply == QMessageBox.StandardButton.Yes,
        )
        cfg.save()

    mgr = ModelManager()
    pet_window_ref = {"processes": [], "closing_processes": []}
    ipc_ref = {"lock": threading.RLock(), "peers": {}}
    main_peer_id = make_peer_id("main")
    ai_status_ref = {"server": None}
    chat_integration_ref = {"server": None, "db": None, "lock": threading.RLock()}
    napcat_ref = {"client": None, "workers": [], "lock": threading.RLock()}
    reminder_ref = {"scheduler": None, "restart_generation": 0}
    event_manager_ref = {"manager": None}
    ai_event_bridge = AiEventBridge()

    char = cfg.get("character", "")
    costume = cfg.get("costume", "")

    from bandori_core.i18n_manager import current_language

    tray_icon = None
    # Qt 6 on macOS needs the tray QMenu parented to a real QWidget so the
    # NSStatusItem can anchor its popup; without it the menu silently fails to
    # appear in NSApplicationActivationPolicyAccessory apps.
    tray_anchor = QWidget()
    tray_ref = {"menu": None, "actions": [], "anchor": tray_anchor}
    quit_ref = {"running": False}

    def init_tray():
        nonlocal tray_icon
        if sys.platform == "darwin":
            try:
                from bandori_platform.macos_status_item import MacOSStatusItem, available as native_status_item_available

                if native_status_item_available():
                    tray_icon = MacOSStatusItem(
                        _tr("MainTray.tooltip"),
                        [
                            {
                                "title": _tr("MainTray.chat"),
                                "callback": lambda: QTimer.singleShot(0, launch_chat_process),
                            },
                            {
                                "title": _tr("MainTray.settings"),
                                "callback": lambda: QTimer.singleShot(
                                    0,
                                    lambda: launch_settings_process(show_launch=False),
                                ),
                            },
                            {
                                "title": _tr("MainTray.exit"),
                                "callback": lambda: QTimer.singleShot(0, quit_all),
                            },
                        ],
                    )
                    return
            except Exception as exc:
                print(f"Native macOS status item failed: {exc}", file=sys.stderr)

        tray_icon = QSystemTrayIcon(app)
        tray_icon.setIcon(load_tray_icon())
        tray_icon.setToolTip(_tr("MainTray.tooltip"))

        menu = QMenu(tray_anchor)
        chat_action = menu.addAction(_tr("MainTray.chat"))
        # QAction.triggered emits ``checked``.  Connecting it directly to
        # launch_chat_process(show=True) accidentally treated the unchecked
        # value as show=False and launched an immediately exiting headless chat.
        chat_action.triggered.connect(lambda _checked=False: launch_chat_process(show=True))
        settings_action = menu.addAction(_tr("MainTray.settings"))
        settings_action.triggered.connect(lambda: launch_settings_process(show_launch=False))
        exit_action = menu.addAction(_tr("MainTray.exit"))
        exit_action.triggered.connect(lambda: QTimer.singleShot(0, quit_all))
        tray_icon.setContextMenu(menu)
        tray_icon.activated.connect(on_tray_activated)
        tray_ref["menu"] = menu
        tray_ref["actions"] = [chat_action, settings_action, exit_action]
        keep_tray_icon_visible(tray_icon)

    def on_tray_activated(reason: QSystemTrayIcon.ActivationReason):
        if reason != QSystemTrayIcon.ActivationReason.Trigger:
            return
        if sys.platform == "darwin":
            return
        launch_settings_process(show_launch=False)

    def refresh_plugin_tray_actions():
        menu = tray_ref.get("menu")
        if menu is None:
            return
        for action in tray_ref.pop("plugin_actions", []):
            menu.removeAction(action)
            action.deleteLater()
        plugin_actions = []
        exit_action = tray_ref.get("actions", [None])[-1]
        for contribution in plugin_supervisor.contributions.list("ui", location="tray"):
            spec = contribution.get("spec", {})
            if not isinstance(spec, dict):
                continue
            action = QAction(str(spec.get("label", contribution.get("id", "")) or ""), menu)
            action.setEnabled(bool(spec.get("enabled", True)))

            def triggered(_checked=False, item=contribution):
                payload = {
                    "plugin_id": item.get("plugin_id", ""),
                    "component_id": item.get("id", ""),
                }
                result = plugin_supervisor.dispatch_event("tray.action.before", payload)
                if not result.get("cancelled"):
                    plugin_supervisor.notify_event("tray.action", result.get("payload", payload))

            action.triggered.connect(triggered)
            menu.insertAction(exit_action, action)
            plugin_actions.append(action)
        tray_ref["plugin_actions"] = plugin_actions

    def quit_all():
        if quit_ref["running"]:
            return
        quit_ref["running"] = True
        if tray_icon is not None:
            tray_icon.hide()

        notify_child_processes_shutdown()
        close_settings_process(force=False, wait=False)
        close_chat_process(force=False, wait=False)
        close_pet_processes(force=False, wait=False)

        # Safety net: if the aboutToQuit handlers block or the event loop
        # stalls, force-terminate after a short delay so the process never
        # hangs on exit.
        def _force_exit():
            os._exit(0)

        force_exit_timer = threading.Timer(1.5, _force_exit)
        force_exit_timer.daemon = True
        force_exit_timer.start()

        scheduler = reminder_ref.get("scheduler")
        if scheduler is not None:
            scheduler.stop()

        def _quit_when_reminders_stop():
            if scheduler is not None and scheduler.has_running_workers():
                QTimer.singleShot(50, _quit_when_reminders_stop)
                return
            app.quit()

        QTimer.singleShot(50, _quit_when_reminders_stop)

    def init_ipc_server():
        def create_ipc_queues():
            queues = []
            try:
                inbound = SharedMemoryLineQueue.create(ipc_inbound_queue_key())
                queues.append(inbound)
                reliable_inbound = SharedMemoryLineQueue.create(
                    ipc_reliable_inbound_queue_key(),
                    slot_count=MAIN_RELIABLE_INBOUND_SLOT_COUNT,
                    slot_size=MAIN_IPC_SLOT_SIZE,
                    fallback_slot_counts=MAIN_RELIABLE_INBOUND_FALLBACK_SLOT_COUNTS,
                )
                queues.append(reliable_inbound)
                outbound = SharedMemoryLineQueue.create(ipc_broadcast_queue_key())
                queues.append(outbound)
                control = SharedMemoryLineQueue.create(
                    ipc_control_queue_key(),
                    slot_count=MAIN_CONTROL_SLOT_COUNT,
                    slot_size=MAIN_IPC_SLOT_SIZE,
                    fallback_slot_counts=MAIN_CONTROL_FALLBACK_SLOT_COUNTS,
                )
                queues.append(control)
            except RuntimeError:
                for queue in reversed(queues):
                    queue.close()
                raise
            return inbound, reliable_inbound, outbound, control

        def start_ipc_polling(inbound, reliable_inbound, outbound, control):
            with ipc_ref["lock"]:
                ipc_ref["inbound"] = inbound
                ipc_ref["reliable_inbound"] = reliable_inbound
                ipc_ref["outbound"] = outbound
                ipc_ref["control"] = control
            poll_timer = QTimer(app)
            poll_state = AdaptivePollInterval(
                active_interval_ms=15,
                idle_interval_ms=75,
                empty_polls_before_idle=40,
            )

            def poll_adaptively():
                interval = poll_state.observe(read_ipc_messages())
                if poll_timer.interval() != interval:
                    poll_timer.setInterval(interval)

            poll_timer.setInterval(poll_state.active_interval_ms)
            poll_timer.timeout.connect(poll_adaptively)
            poll_timer.start()
            cleanup_timer = QTimer(app)
            cleanup_timer.setInterval(3000)
            cleanup_timer.timeout.connect(prune_ipc_peers)
            cleanup_timer.start()
            ipc_ref["poll_timer"] = poll_timer
            ipc_ref["cleanup_timer"] = cleanup_timer

        try:
            inbound, reliable_inbound, outbound, control = create_ipc_queues()
        except RuntimeError as exc:
            first_error = str(exc)
            refresh_ipc_session_name()
            try:
                inbound, reliable_inbound, outbound, control = create_ipc_queues()
            except RuntimeError as retry_exc:
                exc = retry_exc
            else:
                print(f"Shared-memory IPC recovered with a fresh session name after: {first_error}")
                start_ipc_polling(inbound, reliable_inbound, outbound, control)
                return
            error = str(exc)
            message = (
                f"Shared-memory IPC failed to initialize: {error}. "
                "Cross-process features (chat launch, action broadcast, settings "
                "sync) will not work."
            )
            print(message)
            show_system_notification(
                APP_NAME,
                _tr("MainTray.ipc_error_title", default="进程通信启动失败"),
                _tr(
                    "MainTray.ipc_error_text",
                    default="桌宠各窗口间通信未能建立，聊天唤起/设置同步可能失效。请重启程序，若仍出现请重启电脑。",
                ),
            )
            return
        start_ipc_polling(inbound, reliable_inbound, outbound, control)

    def stop_ipc_server():
        with ipc_ref["lock"]:
            queues = [
                ipc_ref.pop("inbound", None),
                ipc_ref.pop("reliable_inbound", None),
                ipc_ref.pop("outbound", None),
                ipc_ref.pop("control", None),
            ]
            timers = [ipc_ref.pop("poll_timer", None), ipc_ref.pop("cleanup_timer", None)]
            ipc_ref["peers"] = {}
        for timer in timers:
            if timer is not None and isValid(timer):
                timer.stop()
                timer.deleteLater()
        for queue in queues:
            if queue is not None:
                queue.close()

    native_services_ref = {}
    settings_process_ref = {}

    def broadcast_ipc_line(line: str, exclude_peer_id: str = ""):
        if line.startswith(("SCREEN_SETTINGS_ACK\t", "SCREEN_STATUS\t")):
            child = settings_process_ref.get("process")
            if child is not None and isValid(child) and child.state() == QProcess.ProcessState.Running:
                child.write((line + "\n").encode("ascii"))
        services = native_services_ref.get("services")
        if services is not None:
            services.handle_line(line)
        reliable = is_reliable_ipc_line(line)
        with ipc_ref["lock"]:
            queue = ipc_ref.get("control") if reliable else ipc_ref.get("outbound")
        if queue is None:
            return False
        return queue.publish(
            encode_ipc_envelope(
                main_peer_id,
                line,
                exclude_peer_id=exclude_peer_id,
                reliable=reliable,
            )
        )

    from bandori_core.settings_bus import SettingsRelay
    settings_relay = SettingsRelay(broadcast_ipc_line)

    ai_event_bridge.line_received.connect(broadcast_ipc_line)

    def deliver_ipc_line(line: str, timeout: float = 1.0) -> bool:
        if threading.current_thread() is threading.main_thread():
            return broadcast_ipc_line(line)
        completion = {"event": threading.Event(), "delivered": False}
        ai_event_bridge.delivery_requested.emit(line, completion)
        if not completion["event"].wait(max(0.0, float(timeout))):
            return False
        return bool(completion["delivered"])

    def _complete_ipc_delivery(line: str, completion: dict):
        try:
            completion["delivered"] = broadcast_ipc_line(line)
        finally:
            completion["event"].set()

    ai_event_bridge.delivery_requested.connect(_complete_ipc_delivery)

    def broadcast_reminder_event(event: dict):
        if not isinstance(event, dict):
            return
        payload = json.dumps(event, ensure_ascii=False)
        broadcast_ipc_line(f"REMINDER_EVENT\t{payload}")

    def notification_available():
        return tray_can_notify(tray_icon)

    def show_system_notification(app_title: str, title: str, text: str):
        if not notification_available():
            return False
        icon = load_tray_icon()
        if not icon.isNull():
            app.setWindowIcon(icon)
            tray_icon.setIcon(icon)
        set_windows_app_user_model_id(APP_AUMID)
        app.setApplicationName(APP_NAME)
        app.setApplicationDisplayName(APP_NAME)
        tray_icon.showMessage(
            str(title or "提醒"),
            str(text or ""),
            QSystemTrayIcon.MessageIcon.Information,
            15_000,
        )
        return True

    def chat_busy():
        prune_ipc_peers()
        return any(p.get("kind") == "CHAT" and p.get("interaction", [True])[0]
                   for p in ipc_ref["peers"].values())

    def publish_screen_status(status):
        settings_relay.round_status(status)

    def screen_conditions_changed():
        scheduler = reminder_ref.get("scheduler")
        if scheduler:
            scheduler.screen_conditions_changed()

    def init_reminder_scheduler(generation=None):
        if generation is None:
            reminder_ref["restart_generation"] += 1
            generation = reminder_ref["restart_generation"]
        elif generation != reminder_ref["restart_generation"]:
            return
        scheduler = reminder_ref.get("scheduler")
        if scheduler is not None:
            scheduler.stop()
            if scheduler.has_running_workers():
                QTimer.singleShot(50, lambda current=generation: init_reminder_scheduler(current))
                return
            scheduler.deleteLater()
        from bandori_core.alarm_manager import ReminderScheduler

        reminder_ref["scheduler"] = ReminderScheduler(
            cfg,
            mgr,
            broadcast_reminder_event,
            show_system_notification,
            app,
            services=native_services_ref["services"], notification_available=notification_available,
            chat_busy=chat_busy, publish_status=publish_screen_status,
        )

    def stop_reminder_scheduler():
        reminder_ref["restart_generation"] += 1
        scheduler = reminder_ref.get("scheduler")
        if scheduler is not None:
            scheduler.stop()
        reminder_ref["scheduler"] = None

    def init_special_event_manager():
        manager = event_manager_ref.get("manager")
        if manager is not None:
            manager.stop()
            manager.deleteLater()
        from bandori_core.event_db_manager import SpecialEvent
        from bandori_core.special_event_manager import SpecialEventManager

        manager = SpecialEventManager(parent=app)

        def on_special_event(event: SpecialEvent):
            if event.event_type == "birthday":
                cfg.load()
                if not bool(cfg.get("birthday_tray_notifications_enabled", True)):
                    return
            title = event.name.get("zh", "")
            try:
                text = event.prompt_template.format(
                    name_zh=event.name.get("zh", ""),
                    month=event.month,
                    day=event.day,
                )
            except (KeyError, ValueError):
                text = event.prompt_template
            show_system_notification(APP_NAME, f"\U0001f389 {title}", text)

        manager.event_detected.connect(on_special_event)
        manager.start()
        event_manager_ref["manager"] = manager

    def stop_special_event_manager():
        manager = event_manager_ref.get("manager")
        if manager is not None:
            manager.stop()
        event_manager_ref["manager"] = None

    def stop_ai_status_server():
        server = ai_status_ref.get("server")
        if server is not None:
            server.stop()
        ai_status_ref["server"] = None

    def stop_chat_integration_server():
        server = chat_integration_ref.get("server")
        if server is not None:
            server.stop()
        chat_integration_ref["server"] = None

    def close_chat_integration_db():
        db = chat_integration_ref.get("db")
        if db is not None:
            db.close()
        chat_integration_ref["db"] = None

    def init_ai_status_server():
        stop_ai_status_server()
        if not cfg.get("ai_status_port_enabled", False):
            return
        from bandori_services.ai_status_server import AiStatusHttpServer
        from bandori_services.local_port_security import ensure_local_port_token

        port = clamp_int(cfg.get("ai_status_port", 38472), 1024, 65535, 38472)
        token = ensure_local_port_token(cfg, "ai_status_token")

        def on_ai_event(event: dict):
            payload = json.dumps(event, ensure_ascii=False)
            ai_event_bridge.line_received.emit(f"AI_EVENT\t{payload}")

        try:
            server = AiStatusHttpServer(port, token, on_ai_event)
            server.start()
        except OSError as exc:
            print(f"AI status port failed to start on 127.0.0.1:{port}: {exc}")
            return
        ai_status_ref["server"] = server

    def chat_integration_db():
        db = chat_integration_ref.get("db")
        if db is None:
            from bandori_core.database_manager import DatabaseManager

            db = DatabaseManager()
            chat_integration_ref["db"] = db
        return db

    def format_chat_overlay(summary: dict) -> str:
        threads = summary.get("threads", []) if isinstance(summary, dict) else []
        lines = []
        for thread in threads[:5]:
            label = thread.get("thread_name") or thread.get("thread_id") or "default"
            platform = thread.get("platform") or "chat"
            unread = int(thread.get("unread_count") or 0)
            lines.append(f"[{platform}] {label}（{unread}）")
            for message in (thread.get("messages") or [])[-3:]:
                sender = message.get("sender_name") or message.get("sender_id") or "unknown"
                content = (message.get("content") or "").replace("\r", " ").replace("\n", " ").strip()
                if len(content) > 80:
                    content = content[:80] + "..."
                lines.append(f"{sender}: {content}")
        return "\n".join(lines)

    def broadcast_chat_overlay(event: dict, stored: dict):
        summary = stored.get("unread", {}) if isinstance(stored, dict) else {}
        total = int(summary.get("total_unread") or 0)
        if total <= 0:
            return False
        overlay = {
            "source": str(event.get("platform") or event.get("source") or "chat"),
            "state": "stream",
            "mode": "replace",
            "title": _tr("ChatIntegration.overlay_title", default="{count} 条未读消息", count=total),
            "text": format_chat_overlay(summary),
            "action": str(event.get("action") or "surprised"),
            "ttl_ms": int(event.get("ttl_ms") or 9000),
            "anchor_to_pet": True,
        }
        character = (event.get("character") or event.get("target_character") or "").strip()
        if character:
            overlay["character"] = character
        line = f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}"
        return deliver_ipc_line(line)

    def handle_chat_integration_message(event: dict) -> dict:
        with chat_integration_ref["lock"]:
            stored = chat_integration_db().add_external_chat_message(event)
        if not stored.get("duplicate"):
            overlay_delivered = broadcast_chat_overlay(event, stored)
            # Queue acceptance is not a read acknowledgement: a later burst can
            # still replace an overlay before a pet consumes it. Only the
            # explicit /chat-read endpoint clears persisted unread messages.
            stored["overlay_delivered"] = overlay_delivered
        return stored

    def handle_chat_integration_read(data: dict) -> dict:
        with chat_integration_ref["lock"]:
            result = chat_integration_db().mark_external_chat_read(
                data.get("platform") or "",
                data.get("thread_id") or data.get("conversation_id") or "",
            )
        overlay = {
            "source": "chat",
            "state": "clear",
            "mode": "replace_raw",
            "text": "",
            "ttl_ms": 1,
        }
        ai_event_bridge.line_received.emit(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")
        return result

    def init_chat_integration_server():
        stop_chat_integration_server()
        if not cfg.get("chat_integration_enabled", False):
            return
        from bandori_chat.chat_integration_server import ChatIntegrationHttpServer
        from bandori_services.local_port_security import ensure_local_port_token

        port = clamp_int(cfg.get("chat_integration_port", 38473), 1024, 65535, 38473)
        token = ensure_local_port_token(cfg, "chat_integration_token")
        try:
            server = ChatIntegrationHttpServer(
                port,
                token,
                handle_chat_integration_message,
                handle_chat_integration_read,
            )
            server.start()
        except OSError as exc:
            print(f"Chat integration port failed to start on 127.0.0.1:{port}: {exc}")
            return
        chat_integration_ref["server"] = server

    def stop_napcat_adapter(force=False):
        with napcat_ref["lock"]:
            client = napcat_ref.get("client")
            workers = list(napcat_ref.get("workers", []))
            napcat_ref["workers"].clear()
        if client is not None:
            client.stop()
            if isValid(client):
                client.deleteLater()

        def delete_worker_when_stopped(worker):
            if not isValid(worker):
                return
            if worker.isRunning():
                QTimer.singleShot(50, lambda w=worker: delete_worker_when_stopped(w))
                return
            worker.deleteLater()

        for worker in workers:
            if isValid(worker) and worker.isRunning():
                cancel = getattr(worker, "cancel", None)
                if callable(cancel):
                    cancel()
                else:
                    worker.requestInterruption()
                if force:
                    worker.wait(500)
            if isValid(worker) and worker.isRunning():
                delete_worker_when_stopped(worker)
                continue
            if isValid(worker):
                worker.deleteLater()
        with napcat_ref["lock"]:
            napcat_ref["client"] = None

    def init_napcat_adapter():
        stop_napcat_adapter()
        if not cfg.get("napcat_enabled", False):
            return
        from bandori_services.napcat_adapter import NapcatClient

        ws_url = str(cfg.get("napcat_ws_url", "") or "").strip()
        if not ws_url:
            return
        token = str(cfg.get("napcat_access_token", "") or "").strip()
        client = NapcatClient(ws_url, token, handle_napcat_message, parent=app)
        napcat_ref["client"] = client
        client.start()
        _napcat_apply_retention()

    def _napcat_should_reply(event: dict) -> bool:
        if not cfg.get("napcat_auto_reply_enabled", False):
            return False
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        if not isinstance(raw_event, dict):
            return False
        message_type = str(raw_event.get("message_type") or "").lower()
        if message_type == "group":
            if cfg.get("napcat_reply_group_at_only", True):
                return onebot_event_mentions_self(raw_event)
            return True
        return bool(cfg.get("napcat_reply_private", True))

    def _napcat_reply_character() -> str:
        explicit = str(cfg.get("napcat_reply_character", "") or "").strip()
        if explicit:
            return explicit
        models = cfg.get("models", [])
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict) and item.get("character"):
                    return str(item["character"])
        return char

    def _napcat_chat_type(event: dict) -> str:
        chat_type = str(event.get("chat_type") or "").lower() if isinstance(event, dict) else ""
        if chat_type in ("group", "private"):
            return chat_type
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        if isinstance(raw_event, dict) and str(raw_event.get("message_type") or "").lower() == "group":
            return "group"
        return "private"

    def _napcat_should_save(chat_type: str) -> bool:
        policy = str(cfg.get("napcat_save_policy", "all") or "all").lower()
        if policy == "overlay_only":
            return False
        if policy == "private_only":
            return chat_type != "group"
        return True

    def broadcast_napcat_transient_overlay(event: dict):
        # Notification-only path for messages we are NOT persisting (save policy
        # = overlay_only, or private_only applied to a group message). Shows the
        # single incoming message in the floating window without a DB write.
        content = str(event.get("text") or event.get("content") or "")
        content = content.replace("\r", " ").replace("\n", " ").strip()
        if not content:
            return
        if len(content) > 80:
            content = content[:80] + "..."
        sender = str(event.get("sender_name") or event.get("sender_id") or "").strip()
        body = f"{sender}: {content}" if sender else content
        overlay = {
            "source": str(event.get("platform") or "qq"),
            "state": "stream",
            "mode": "replace",
            "title": str(event.get("thread_name") or "").strip()
            or _tr("ChatIntegration.overlay_new_message", default="新消息"),
            "text": body,
            "action": "surprised",
            "ttl_ms": 9000,
            "anchor_to_pet": True,
        }
        broadcast_ipc_line(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")

    def _napcat_apply_retention():
        # Auto-delete expired records for chat types whose retention mode is "auto".
        try:
            with chat_integration_ref["lock"]:
                db = chat_integration_db()
                db.prune_external_group_chat_limit()
                if str(cfg.get("napcat_group_retention_mode", "manual") or "manual").lower() == "auto":
                    db.purge_external_chat_older_than(cfg.get("napcat_group_retention_days", 7), chat_type="group")
                if str(cfg.get("napcat_private_retention_mode", "manual") or "manual").lower() == "auto":
                    db.purge_external_chat_older_than(cfg.get("napcat_private_retention_days", 30), chat_type="private")
        except Exception as exc:
            print(f"NapCat retention cleanup failed: {exc}")

    def handle_napcat_message(event: dict):
        duplicate = False
        if _napcat_should_save(_napcat_chat_type(event)):
            try:
                stored = handle_chat_integration_message(event)
                duplicate = bool(stored.get("duplicate"))
            except Exception as exc:
                print(f"NapCat message handling failed: {exc}")
                return
            _napcat_apply_retention()
        else:
            broadcast_napcat_transient_overlay(event)
        if not duplicate and _napcat_should_reply(event):
            _napcat_generate_reply(event)

    def _napcat_generate_reply(event: dict):
        from bandori_llm.llm_manager import NonStreamWorker, build_system_prompt, strip_action_tags

        api_url = str(cfg.get("llm_api_url", "") or "").strip()
        api_key = str(cfg.get("llm_api_key", "") or "").strip()
        model_id = str(cfg.get("llm_model_id", "") or "").strip()
        if not api_url or not api_key or not model_id:
            return
        character = _napcat_reply_character()
        system_prompt = build_system_prompt(character, cfg)
        if not system_prompt:
            return
        sender_name = str(event.get("sender_name") or "对方")
        user_text = f"{sender_name}：{event.get('text') or ''}".strip()
        try:
            with chat_integration_ref["lock"]:
                context = chat_integration_db().external_chat_context_text(
                    platform=str(event.get("platform") or ""),
                    thread_id=str(event.get("thread_id") or ""),
                    chat_type=_napcat_chat_type(event),
                )
        except Exception:
            context = ""
        if context:
            user_text += "\n\n【最近外部聊天上下文】\n" + context
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]
        enable_thinking = cfg.get("llm_enable_thinking", None)
        worker = NonStreamWorker(api_url, api_key, model_id, messages, enable_thinking, app)
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        character_for_event = character
        cleanup_state = {"done": False, "timed_out": False}

        # Bound to the worker's lifetime rather than fired and forgotten: a
        # reply that finishes early cancels this immediately, so high-frequency
        # group messages don't pile up timers waiting out the full timeout.
        timeout_timer = QTimer(app)
        timeout_timer.setSingleShot(True)
        timeout_timer.setInterval(130_000)
        force_cleanup_timer = QTimer(app)
        force_cleanup_timer.setSingleShot(True)
        force_cleanup_timer.setInterval(5_000)

        def _stop_timeout_timer():
            if isValid(timeout_timer):
                timeout_timer.stop()
                timeout_timer.deleteLater()
            if isValid(force_cleanup_timer):
                force_cleanup_timer.stop()
                force_cleanup_timer.deleteLater()

        def _cleanup(delete_later=True):
            _stop_timeout_timer()
            with napcat_ref["lock"]:
                if cleanup_state["done"]:
                    return False
                cleanup_state["done"] = True
                if worker in napcat_ref["workers"]:
                    napcat_ref["workers"].remove(worker)
            if delete_later and isValid(worker):
                worker.deleteLater()
            return True

        def _on_timeout():
            cleanup_state["timed_out"] = True
            if isValid(worker) and worker.isRunning():
                worker.cancel()
                force_cleanup_timer.start()
            else:
                _cleanup()

        def _force_timeout_cleanup():
            if not isValid(worker):
                _cleanup(delete_later=False)
                return
            if worker.isRunning():
                force_cleanup_timer.start()
                return
            _cleanup()

        def _on_destroyed():
            _stop_timeout_timer()
            with napcat_ref["lock"]:
                cleanup_state["done"] = True
                if worker in napcat_ref["workers"]:
                    napcat_ref["workers"].remove(worker)

        def _on_finished(full_text, _reasoning, _actions):
            if not _cleanup(delete_later=False):
                return
            if cleanup_state["timed_out"]:
                if isValid(worker):
                    worker.deleteLater()
                return
            clean = strip_action_tags(full_text)
            with napcat_ref["lock"]:
                client = napcat_ref.get("client")
            if clean and client is not None and isinstance(raw_event, dict):
                reply_sent = client.send_reply(
                    raw_event,
                    clean,
                    mention_sender=bool(cfg.get("napcat_reply_mention_sender", True)),
                )
                if reply_sent:
                    overlay = {
                        "source": "napcat",
                        "state": "stream",
                        "mode": "replace",
                        "title": _tr("ChatIntegration.napcat_reply_title", default="已回复 QQ"),
                        "text": clean,
                        "action": "smile",
                        "ttl_ms": 9000,
                        "anchor_to_pet": True,
                        "character": character_for_event,
                    }
                    ai_event_bridge.line_received.emit(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")
                else:
                    print("NapCat auto-reply could not be queued: connection is unavailable")
            if isValid(worker):
                worker.deleteLater()

        def _on_error(message):
            print(f"NapCat auto-reply failed: {message}")
            _cleanup()

        worker.finished.connect(_on_finished)
        worker.error.connect(_on_error)
        worker.destroyed.connect(_on_destroyed)
        timeout_timer.timeout.connect(_on_timeout)
        force_cleanup_timer.timeout.connect(_force_timeout_cleanup)
        with napcat_ref["lock"]:
            napcat_ref["workers"].append(worker)
        worker.start()
        timeout_timer.start()

    def read_ipc_messages():
        with ipc_ref["lock"]:
            reliable_queue = ipc_ref.get("reliable_inbound")
            queue = ipc_ref.get("inbound")
        if reliable_queue is None or queue is None:
            return False
        raw_lines = reliable_queue.read_available(max_messages=200)
        raw_lines += coalesce_latest_peer_positions(
            queue.read_available(max_messages=200)
        )
        for raw_line in raw_lines:
            envelope = decode_ipc_envelope(raw_line)
            if not envelope.line:
                continue
            if envelope.line.startswith(("REGISTER\t", "UNREGISTER\t")):
                handle_ipc_line(envelope.line, source_peer_id=envelope.sender_id)
                continue
            touch_ipc_peer(envelope.sender_id)
            handle_ipc_line(envelope.line, source_peer_id=envelope.sender_id)
        return bool(raw_lines)
    def touch_ipc_peer(peer_id: str):
        if not peer_id:
            return
        with ipc_ref["lock"]:
            peer = ipc_ref.setdefault("peers", {}).get(peer_id)
            if peer is not None:
                peer["last_seen"] = time.monotonic()

    def register_ipc_peer(line: str, peer_id: str):
        if not peer_id:
            return False
        parts = line.split("\t")
        kind = parts[1].strip().upper() if len(parts) >= 2 else "UNKNOWN"
        character = parts[2].strip() if len(parts) >= 3 else ""
        with ipc_ref["lock"]:
            is_new_peer = peer_id not in ipc_ref.setdefault("peers", {})
            ipc_ref["peers"].setdefault(peer_id, {}).update({
                "kind": kind,
                "character": character,
                "last_seen": time.monotonic(),
            })
        if is_new_peer:
            settings_relay.replay()
        if is_new_peer and kind == "SETTINGS":
            settings_relay.replay_status()
        return is_new_peer

    def remove_ipc_peers(peer_ids) -> list[str]:
        peer_ids = {str(peer_id or "") for peer_id in peer_ids if peer_id}
        if not peer_ids:
            return []
        with ipc_ref["lock"]:
            peers = ipc_ref.setdefault("peers", {})
            removed = [
                peers.pop(peer_id)
                for peer_id in peer_ids
                if peer_id in peers
            ]
            offline_characters = pet_characters_without_active_peers(
                removed,
                peers.values(),
            )
        return offline_characters

    def broadcast_offline_pet_characters(characters) -> None:
        for character in characters:
            payload = json.dumps({"character": character}, ensure_ascii=False)
            broadcast_ipc_line(f"PEER_OFFLINE\t{payload}")

    def unregister_ipc_peer(peer_id: str) -> bool:
        offline_characters = remove_ipc_peers([peer_id])
        broadcast_offline_pet_characters(offline_characters)
        return bool(offline_characters)

    def prune_ipc_peers(max_age_seconds: float = 8.0):
        now = time.monotonic()
        with ipc_ref["lock"]:
            peers = ipc_ref.setdefault("peers", {})
            stale = [
                peer_id
                for peer_id, peer in peers.items()
                if now - float(peer.get("last_seen", 0.0)) > max_age_seconds
            ]
        broadcast_offline_pet_characters(remove_ipc_peers(stale))

    def clear_ipc_peers(kind: str = ""):
        normalized = str(kind or "").upper()
        with ipc_ref["lock"]:
            peers = ipc_ref.setdefault("peers", {})
            if not normalized:
                peers.clear()
                return
            stale = [
                peer_id
                for peer_id, peer in peers.items()
                if str(peer.get("kind", "") or "").upper() == normalized
            ]
            for peer_id in stale:
                peers.pop(peer_id, None)

    def has_registered_pet_clients() -> bool:
        prune_ipc_peers()
        with ipc_ref["lock"]:
            return any(
                peer.get("kind") == "PET"
                for peer in ipc_ref.get("peers", {}).values()
            )

    def is_registered_pet_peer(peer_id: str) -> bool:
        if not peer_id:
            return False
        with ipc_ref["lock"]:
            peer = ipc_ref.setdefault("peers", {}).get(peer_id)
            return bool(peer and str(peer.get("kind", "") or "").upper() == "PET")

    def handle_ipc_line(line: str, source_peer_id: str = ""):
        if line.startswith("REGISTER\t"):
            register_ipc_peer(line, source_peer_id)
            return
        if line.startswith("UNREGISTER\t"):
            unregister_ipc_peer(source_peer_id)
            return
        if line.startswith("CHAT_INTERACTION\t"):
            peer = ipc_ref["peers"].get(source_peer_id)
            if not peer or peer["kind"] != "CHAT":
                return
            try:
                state = json.loads(line.partition("\t")[2])
            except ValueError:
                return
            if not isinstance(state, list) or len(state) != 4 or type(state[0]) is not bool:
                return
            old = peer.get("interaction")
            if old != state:
                peer["interaction"] = state
                if old and old[1:] != state[1:]:
                    services = native_services_ref.get("services")
                    if services:
                        services.conversation_left(*old[1:])
                screen_conditions_changed()
            return
        if line.startswith("NATIVE_EVENT\t"):
            if is_registered_pet_peer(source_peer_id):
                try:
                    event = json.loads(line.split("\t", 1)[1])
                except (ValueError, IndexError):
                    return
                services = native_services_ref.get("services")
                if services is not None and isinstance(event, dict):
                    if not any(p.property("pet_instance") == source_peer_id for p in pet_window_ref["processes"] if isValid(p)):
                        return
                    event["instance"] = source_peer_id
                    services.handle_event(event)
        elif line.startswith("EMOTION\t") or line.startswith("NATIVE_CONTROL\t"):
            broadcast_ipc_line(line)
        elif line.startswith("ACTION\t") or line.startswith("LIP\t"):
            broadcast_ipc_line(line)
        elif line.startswith("POKE_USER\t"):
            broadcast_ipc_line(line)
        elif line.startswith("AI_EVENT\t"):
            broadcast_ipc_line(line)
        elif line.startswith("CHAT_EVENT\t"):
            broadcast_ipc_line(line)
        elif line.startswith("REMINDER_EVENT\t"):
            broadcast_ipc_line(line)
        elif line.startswith("PEER_POS\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("PEER_DRAG\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("PEER_DRAG_END\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("PREVIEW_MOTION\t"):
            broadcast_ipc_line(line)
        elif line.startswith("LAYER_ORDER\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("RADIAL_MENU_OPEN\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("RADIAL_MENU_CLOSED\t"):
            if is_registered_pet_peer(source_peer_id):
                broadcast_ipc_line(line)
        elif line.startswith("OUTFIT_DESCRIPTION\t"):
            try:
                entry = json.loads(line.split("\t", 1)[1])
            except (json.JSONDecodeError, IndexError):
                return
            if not isinstance(entry, dict):
                return
            character = str(entry.get("character", "") or "").strip()
            costume = str(entry.get("costume", "") or "").strip()
            normalized = normalize_outfit_descriptions({
                outfit_description_key(character, costume): entry,
            })
            if not normalized:
                return
            cfg.load()
            descriptions = normalize_outfit_descriptions(
                cfg.get(OUTFIT_DESCRIPTIONS_KEY, {})
            )
            descriptions.update(normalized)
            cfg.set(OUTFIT_DESCRIPTIONS_KEY, descriptions)
            cfg.save()
        elif line == "FOCUS_CHAT" or line.startswith("FOCUS_CHAT\t"):
            broadcast_ipc_line(line, exclude_peer_id=source_peer_id)
        elif line == "FOCUS_SETTINGS":
            broadcast_ipc_line(line, exclude_peer_id=source_peer_id)
        elif line.startswith("OPEN_SETTINGS"):
            handle_open_settings_request(line)
        elif line.startswith(("MODEL\t", "SETTINGS\t", "SCREEN_SETTINGS_QUERY\t")) or line == "LAUNCH":
            handle_settings_line(line, source_peer_id=source_peer_id)

    def notify_child_processes_shutdown():
        broadcast_ipc_line("SHUTDOWN")

    def configured_models():
        from bandori_core.config_manager import load_configured_models

        result = load_configured_models(cfg, mgr)
        if not result and char and costume and mgr.get_model_json_path(char, costume):
            result.append({"character": char, "costume": costume, "path": mgr.get_model_json_path(char, costume)})
        return result

    def save_config():
        cfg.load()
        cfg.set("language", current_language())
        cfg.save()
        cfg.flush_save()

    def _close_qprocess(process, force=False, wait=True):
        if not process or not isValid(process):
            return
        if wait:
            try:
                process.finished.disconnect()
            except RuntimeError:
                pass
        if process.state() != QProcess.ProcessState.NotRunning:
            if force:
                process.kill()
                if not wait:
                    try:
                        process.finished.connect(process.deleteLater)
                    except (RuntimeError, TypeError):
                        pass
                    return
                process.waitForFinished(250)
            else:
                process.terminate()
                if not wait:
                    def kill_if_still_running(p=process):
                        if isValid(p) and p.state() != QProcess.ProcessState.NotRunning:
                            p.kill()

                    QTimer.singleShot(800, kill_if_still_running)
                    return
                if not process.waitForFinished(1000):
                    process.kill()
                    process.waitForFinished(1000)
        process.deleteLater()

    def close_pet_processes(force=False, wait=True):
        clear_ipc_peers("PET")
        processes = [
            process
            for process in list(pet_window_ref.get("processes", []))
            if process and isValid(process)
        ]
        if force and wait:
            for process in processes:
                if process.state() != QProcess.ProcessState.NotRunning:
                    try:
                        process.finished.disconnect()
                    except RuntimeError:
                        pass
                    process.kill()
            for process in processes:
                if process.state() != QProcess.ProcessState.NotRunning:
                    process.waitForFinished(250)
                process.deleteLater()
            pet_window_ref["processes"] = []
            return
        for process in processes:
            if not wait:
                process_state = process.state()
                if process_state != QProcess.ProcessState.NotRunning:
                    closing = pet_window_ref.setdefault("closing_processes", [])
                    if process not in closing:
                        closing.append(process)
            _close_qprocess(process, force, wait=wait)
        pet_window_ref["processes"] = []

    def close_settings_process(force=False, wait=True):
        process = settings_process_ref.get("process")
        _close_qprocess(process, force, wait=wait)
        settings_process_ref.pop("process", None)
        settings_process_ref.pop("show_launch", None)

    def close_chat_process(force=False, wait=True):
        process = chat_process_ref.get("process")
        _close_qprocess(process, force, wait=wait)
        chat_process_ref.pop("process", None)

    def has_active_pet_processes() -> bool:
        return any(
            process
            and isValid(process)
            and process.state() != QProcess.ProcessState.NotRunning
            for process in pet_window_ref.get("processes", [])
        )

    def on_model_selected(selected_char, selected_costume, relaunch=False):
        nonlocal char, costume
        model_changed = (
            selected_char != pet_window_ref.get("char", char)
            or selected_costume != pet_window_ref.get("costume", costume)
        )
        char = selected_char
        costume = selected_costume
        pet_window_ref["char"] = selected_char
        pet_window_ref["costume"] = selected_costume
        if relaunch or (model_changed and has_active_pet_processes()):
            launch_pet()

    def _models_runtime_signature(models) -> tuple:
        if not isinstance(models, list):
            return ()
        signature = []
        for item in models:
            if not isinstance(item, dict):
                continue
            signature.append((
                str(item.get("character", "") or "").strip(),
                str(item.get("costume", "") or "").strip(),
                str(item.get("path", "") or "").strip(),
                str(item.get("pet_mode", "live2d") or "live2d").strip(),
            ))
        return tuple(signature)

    def on_settings_changed(data):
        nonlocal char, costume
        _SETTINGS_MAP = (
            ("fps", "fps", 120),
            ("show_fps", "show_fps", False),
            ("opacity", "opacity", 1.0),
            ("dark_theme", "dark", False),
            ("vsync", "vsync", True),
            ("gpu_acceleration", "gpu_acceleration", True),
            ("music_bounce_enabled", "music_bounce_enabled", False),
            ("game_topmost", "game_topmost", False),
            ("obs_window_capture_compatible", "obs_window_capture_compatible", False),
            ("chat_window_normal_window", "chat_window_normal_window", False),
            ("chat_attachment_auto_cleanup_enabled", "chat_attachment_auto_cleanup_enabled", False),
            ("chat_attachment_retention_days", "chat_attachment_retention_days", 30),
            ("hide_live2d_model", "hide_live2d_model", False),
            ("live2d_idle_actions_enabled", "live2d_idle_actions_enabled", True),
            ("live2d_random_actions_enabled", "live2d_random_actions_enabled", True),
            ("live2d_head_tracking_enabled", "live2d_head_tracking_enabled", True),
            ("live2d_mutual_gaze_enabled", "live2d_mutual_gaze_enabled", False),
            ("move_all_roles_together", "move_all_roles_together", False),
            ("poke_motion", "poke_motion", ""),
            ("poke_expression", "poke_expression", ""),
            ("birthday_tray_notifications_enabled", "birthday_tray_notifications_enabled", True),
            ("live2d_quality", "live2d_quality", "balanced"),
            # Model zoom defaults to 100%; the native layout applies screen DPI.
            ("live2d_scale", "live2d_scale", DEFAULTS["live2d_scale"]),
            ("moc3_leg_crop_enabled", "moc3_leg_crop_enabled", DEFAULTS["moc3_leg_crop_enabled"]),
            ("moc3_visible_height", "moc3_visible_height", DEFAULTS["moc3_visible_height"]),
            ("compact_ai_window_enabled", "compact_ai_window_enabled", False),
            ("compact_ai_window_opacity", "compact_ai_window_opacity", 44),
            ("compact_ai_window_font_size", "compact_ai_window_font_size", 12),
            ("compact_ai_window_background_color", "compact_ai_window_background_color", ""),
            ("compact_ai_window_text_color", "compact_ai_window_text_color", "#24242a"),
            ("compact_ai_window_auto_hide", "compact_ai_window_auto_hide", False),
            ("compact_ai_window_auto_hide_seconds", "compact_ai_window_auto_hide_seconds", 8),
            ("compact_ai_window_show_on_hover", "compact_ai_window_show_on_hover", True),
            ("ai_event_overlay_enabled", "ai_event_overlay_enabled", False),
            ("ai_status_port_enabled", "ai_status_port_enabled", False),
            ("ai_status_port", "ai_status_port", 38472),
            ("ai_status_token", "ai_status_token", ""),
            ("chat_integration_enabled", "chat_integration_enabled", False),
            ("chat_integration_overlay_enabled", "chat_integration_overlay_enabled", True),
            ("chat_integration_include_context", "chat_integration_include_context", True),
            ("chat_integration_port", "chat_integration_port", 38473),
            ("chat_integration_token", "chat_integration_token", ""),
            ("napcat_enabled", "napcat_enabled", False),
            ("napcat_ws_url", "napcat_ws_url", "ws://127.0.0.1:3001"),
            ("napcat_access_token", "napcat_access_token", ""),
            ("napcat_auto_reply_enabled", "napcat_auto_reply_enabled", False),
            ("napcat_reply_private", "napcat_reply_private", True),
            ("napcat_reply_group_at_only", "napcat_reply_group_at_only", True),
            ("napcat_reply_mention_sender", "napcat_reply_mention_sender", True),
            ("napcat_reply_character", "napcat_reply_character", ""),
            ("napcat_save_policy", "napcat_save_policy", "all"),
            ("napcat_group_retention_mode", "napcat_group_retention_mode", "manual"),
            ("napcat_group_retention_days", "napcat_group_retention_days", 7),
            ("napcat_private_retention_mode", "napcat_private_retention_mode", "manual"),
            ("napcat_private_retention_days", "napcat_private_retention_days", 30),
            ("screen_awareness_enabled", "screen_awareness_enabled", False),
            ("screen_awareness_interval_minutes", "screen_awareness_interval_minutes", 30),
            ("screen_awareness_character_mode", "screen_awareness_character_mode", "random_visible"),
            ("screen_awareness_character", "screen_awareness_character", ""),
            ("screen_awareness_max_screenshot_width", "screen_awareness_max_screenshot_width", 1920),
            ("screen_awareness_model_mode", "screen_awareness_model_mode", "main"),
            ("screen_awareness_display_mode", "screen_awareness_display_mode", "floating"),
            ("screen_awareness_include_process_name", "screen_awareness_include_process_name", True),
            ("screen_awareness_include_window_title", "screen_awareness_include_window_title", False),
        )
        language = data.get("language")
        selected_char = str(data.get("character", "") or "").strip()
        selected_costume = str(data.get("costume", "") or "").strip()
        selected_model_changed = bool(selected_char and selected_costume) and (
            selected_char != pet_window_ref.get("char", char)
            or selected_costume != pet_window_ref.get("costume", costume)
        )
        old_models_signature = _models_runtime_signature(cfg.get("models", []))
        new_models_signature = (
            _models_runtime_signature(data.get("models", []))
            if "models" in data
            else old_models_signature
        )
        models_runtime_changed = "models" in data and new_models_signature != old_models_signature
        old_vsync = bool(cfg.get("vsync", True))
        requested_vsync = bool(data.get("vsync", old_vsync))
        vsync_changed = "vsync" in data and requested_vsync != old_vsync
        pet_relaunch_requested = has_active_pet_processes() and (
            selected_model_changed
            or models_runtime_changed
            or vsync_changed
        )
        ai_status_keys = ("ai_status_port_enabled", "ai_status_port", "ai_status_token")
        chat_integration_keys = (
            "chat_integration_enabled", "chat_integration_port", "chat_integration_token"
        )
        napcat_keys = (
            "napcat_enabled", "napcat_ws_url", "napcat_access_token",
            "napcat_auto_reply_enabled", "napcat_reply_private", "napcat_reply_group_at_only",
            "napcat_reply_mention_sender", "napcat_reply_character", "napcat_save_policy",
            "napcat_group_retention_mode", "napcat_group_retention_days",
            "napcat_private_retention_mode", "napcat_private_retention_days",
        )
        attachment_retention_keys = (
            "chat_attachment_auto_cleanup_enabled", "chat_attachment_retention_days"
        )
        from bandori_platform.screen_awareness_config import SCREEN_RECEIVER_KEYS
        reminder_keys = (
            "alarms", "pomodoros", "proactive_companion", "proactive_care_policy",
            "reminder_display_mode", "screen_awareness_enabled",
            "screen_awareness_interval_minutes", "screen_awareness_character_mode",
            "screen_awareness_character", "screen_awareness_max_screenshot_width",
            "screen_awareness_model_mode", "screen_awareness_display_mode",
            "screen_awareness_include_process_name", "screen_awareness_include_window_title",
            *SCREEN_RECEIVER_KEYS,
        )
        old_ai_status = tuple(cfg.get(key) for key in ai_status_keys)
        old_chat_integration = tuple(cfg.get(key) for key in chat_integration_keys)
        old_napcat = tuple(cfg.get(key) for key in napcat_keys)
        old_attachment_retention = tuple(cfg.get(key) for key in attachment_retention_keys)
        old_reminder = tuple(cfg.get(key) for key in reminder_keys)
        from bandori_core.proactive_care_policy import editable_care_policy, RUNTIME_FIELDS
        patch, refs = {}, {}
        for cfg_key, ref_key, default in _SETTINGS_MAP:
            if cfg_key not in data:
                continue
            value = data[cfg_key]
            if cfg_key in ("ai_status_port", "chat_integration_port"):
                value = clamp_int(value, 1024, 65535, default)
            elif cfg_key == "compact_ai_window_auto_hide_seconds":
                value = clamp_int(value, 1, 600, default)
            elif cfg_key == "moc3_leg_crop_enabled":
                value = bool(value)
            elif cfg_key == "moc3_visible_height":
                value = clamp_moc3_visible_height(value, default)
            patch[cfg_key] = value
            refs[ref_key] = value
        if language:
            patch["language"] = refs["language"] = language
        for key in (
            *SCREEN_RECEIVER_KEYS,
            "user_name",
            "user_avatar_color",
            "user_avatar_path",
            "user_profiles",
            "active_user_profile",
            "pov_mode",
            "pov_custom_prompt",
            "pov_custom_personas",
            "pov_role_character",
            "character_persona_presets",
            "character_persona_active",
            "model_action_settings",
            "models",
            "alarms",
            "pomodoros",
            "proactive_companion",
            "proactive_care_policy",
            "reminder_display_mode",
        ):
            if key in data and (data[key] is not None or key in SCREEN_RECEIVER_KEYS):
                value = data[key]
                if key == "proactive_care_policy":
                    policy = cfg.get(key, {})
                    value = {**editable_care_policy({**policy, **value}),
                             **{k: policy.get(k, "") for k in RUNTIME_FIELDS}}
                patch[key] = value
        if selected_char and selected_costume:
            patch.update(character=selected_char, costume=selected_costume)
            refs.update(char=selected_char, costume=selected_costume)
        from bandori_core.settings_bus import commit_settings_patch
        if not commit_settings_patch(cfg, patch):
            return False
        data.update(patch)  # Publish the accepted, clamped patch; transient controls remain separate.
        pet_window_ref.update(refs)
        if language:
            set_language(language)
        if selected_char and selected_costume:
            char, costume = selected_char, selected_costume
        if pet_relaunch_requested:
            pet_window_ref["suppress_next_model_relaunch"] = (selected_char, selected_costume)
            launch_pet(persist_config=False)
        new_ai_status = tuple(cfg.get(key) for key in ai_status_keys)
        new_chat_integration = tuple(cfg.get(key) for key in chat_integration_keys)
        new_napcat = tuple(cfg.get(key) for key in napcat_keys)
        new_attachment_retention = tuple(cfg.get(key) for key in attachment_retention_keys)
        new_reminder = tuple(cfg.get(key) for key in reminder_keys)
        if old_ai_status != new_ai_status or (cfg.get("ai_status_port_enabled", False) and ai_status_ref.get("server") is None):
            init_ai_status_server()
        if old_chat_integration != new_chat_integration or (cfg.get("chat_integration_enabled", False) and chat_integration_ref.get("server") is None):
            init_chat_integration_server()
        if old_napcat != new_napcat or (cfg.get("napcat_enabled", False) and napcat_ref.get("client") is None):
            init_napcat_adapter()
        if old_attachment_retention != new_attachment_retention:
            apply_chat_attachment_retention()
        scheduler = reminder_ref.get("scheduler")
        if scheduler is not None:
            if old_reminder != new_reminder:
                scheduler.reload()
            scheduler.screen_conditions_changed(recovery=old_reminder != new_reminder)
        return True

    def launch_pet(persist_config=True, *, rescan_models=True):
        nonlocal mgr
        if persist_config:
            cfg.load()
        if rescan_models:
            mgr = ModelManager()
        language = cfg.get("language")
        if language:
            set_language(language)
        dark = cfg.get("dark_theme")
        if dark is not None:
            apply_app_theme(dark, include_fluent=False)
        models = configured_models()
        selected_char = pet_window_ref.get("char")
        selected_costume = pet_window_ref.get("costume")
        if not models and selected_char and selected_costume:
            path = mgr.get_model_json_path(selected_char, selected_costume)
            if path:
                models.append({"character": selected_char, "costume": selected_costume, "path": path})
        services = native_services_ref.get("services")
        if services is not None:
            services.configure_models(models)
        old_processes = [
            process
            for process in list(pet_window_ref.get("processes", []))
            if process and isValid(process)
        ]
        clear_ipc_peers("PET")
        pet_window_ref["processes"] = []
        for idx, model in enumerate(models):
            process = QProcess(app)
            from bandori_core.native_pet import native_program_and_args
            try:
                program, arguments = native_program_and_args(
                    BASE_DIR, model["character"], model["costume"], model["path"], index=idx,
                )
            except OSError as exc:
                QMessageBox.critical(None, APP_NAME, str(exc))
                process.deleteLater()
                continue
            process.setProgram(program)
            process.setArguments(arguments)
            process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
            process.readyReadStandardError.connect(lambda p=process: _read_process_error(p))
            process.finished.connect(lambda *args, p=process: clear_pet_process(p))
            pet_window_ref["processes"].append(process)
            process.setWorkingDirectory(BASE_DIR)
            process.started.connect(lambda p=process: p.setProperty("pet_instance", f"native-pet-{p.processId()}"))
            process.start()
        for process in old_processes:
            if process.state() != QProcess.ProcessState.NotRunning:
                closing = pet_window_ref.setdefault("closing_processes", [])
                if process not in closing:
                    closing.append(process)
            _close_qprocess(process, force=False, wait=False)

    def _read_process_error(process):
        if not isValid(process):
            return
        data = bytes(process.readAllStandardError()).decode("utf-8", errors="replace").strip()
        if data:
            try:
                print(data)
            except UnicodeEncodeError:
                safe = data.encode("ascii", errors="replace").decode("ascii")
                print(safe)

    def _read_settings_process_output(process):
        if not isValid(process):
            return
        data = bytes(process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if not data:
            return
        buffer = settings_process_ref.get("stdout_buffer", "") + data
        lines = buffer.split("\n")
        settings_process_ref["stdout_buffer"] = lines.pop() if lines else ""
        for line in lines:
            line = line.rstrip("\r")
            if line:
                handle_settings_line(line)

    def clear_pet_process(process):
        if not isValid(process):
            return
        processes = pet_window_ref.get("processes", [])
        if process in processes:
            processes.remove(process)
        closing_processes = pet_window_ref.get("closing_processes", [])
        if process in closing_processes:
            closing_processes.remove(process)
        instance = process.property("pet_instance")
        services = native_services_ref.get("services")
        if services and instance:
            for role in list(services.roles.values()):
                if role.get("instance") == instance:
                    broadcast_offline_pet_characters([role["character"]])
        process.deleteLater()

    chat_process_ref = {}

    def clear_chat_process(process):
        if not isValid(process):
            return
        if chat_process_ref.get("process") is process:
            chat_process_ref.pop("process", None)
        process.deleteLater()

    def launch_chat_process(show=True):
        existing = chat_process_ref.get("process")
        if existing is not None and existing.state() != QProcess.ProcessState.NotRunning:
            if show:
                broadcast_ipc_line("FOCUS_CHAT")
            return

        cfg.load()
        current_char = cfg.get("character", char)
        current_costume = cfg.get("costume", costume)
        if not (current_char and current_char in mgr.characters):
            models = configured_models()
            if models:
                current_char = models[0].get("character", "")
                current_costume = models[0].get("costume", current_costume)
        if not current_char:
            launch_settings_process(show_launch=False)
            return

        if show and pet_window_ref.get("processes") and has_registered_pet_clients():
            broadcast_ipc_line(f"OPEN_CHAT\t{current_char}")
            return

        group_characters = []
        seen_group_characters = set()
        for model in configured_models():
            model_char = model.get("character", "")
            if model_char and model_char not in seen_group_characters:
                group_characters.append(model_char)
                seen_group_characters.add(model_char)
        if current_char not in seen_group_characters:
            group_characters.insert(0, current_char)

        screen = app.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            pet_x = available.center().x()
            pet_y = available.center().y()
        else:
            pet_x = 100
            pet_y = 100

        process = QProcess(app)
        chat_arguments = [
            "--character", current_char,
            "--pet-x", str(pet_x),
            "--pet-y", str(pet_y),
            "--pet-w", "1",
            "--pet-h", "1",
            "--group-characters", json.dumps(group_characters, ensure_ascii=False),
        ]
        if not show:
            chat_arguments.append("--headless")
        program, arguments = process_program_and_args(BASE_DIR, "chat_process.py", chat_arguments)
        process.setProgram(program)
        process.setArguments(arguments)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        process.readyReadStandardError.connect(lambda p=process: _read_process_error(p))
        process.finished.connect(lambda *args, p=process: clear_chat_process(p))
        process.errorOccurred.connect(lambda _error, p=process: clear_chat_process(p))
        chat_process_ref["process"] = process
        process.setWorkingDirectory(BASE_DIR)
        process.start()

    def handle_settings_line(line, source_peer_id=""):
        if line.startswith("SCREEN_SETTINGS_QUERY\t"):
            settings_relay.query(line.partition("\t")[2])
        elif line.startswith("MODEL\t"):
            parts = line.split("\t")
            if len(parts) >= 3:
                character = parts[1].strip()
                costume = parts[2].strip()
                if not character or not costume:
                    return
                relaunch = (
                    parts[3] == "RELAUNCH"
                    if len(parts) >= 4
                    else not settings_process_ref.get("show_launch", True)
                )
                suppressed = pet_window_ref.pop("suppress_next_model_relaunch", None)
                if suppressed == (character, costume):
                    relaunch = False
                on_model_selected(character, costume, relaunch=relaunch)
        elif line.startswith("SETTINGS\t"):
            try:
                payload = json.loads(line.split("\t", 1)[1])
            except json.JSONDecodeError:
                return

            def test():
                if not reminder_ref.get("scheduler"):
                    init_reminder_scheduler()
                reminder_ref["scheduler"].trigger_screen_awareness_now()

            if not settings_relay.accept(payload, on_settings_changed, test, source_peer_id):
                return False
            if bool(payload.get("companion_enabled", cfg.get("companion_enabled", False))):
                QTimer.singleShot(0, lambda: launch_chat_process(show=False))
            return True
        elif line == "LAUNCH":
            settings_process_ref["launched"] = True
            launch_pet(persist_config=False)
        elif line == "EXIT":
            quit_all()

    def clear_settings_process(process):
        if not isValid(process):
            return
        if settings_process_ref.get("process") is process:
            settings_process_ref.pop("process", None)
            settings_process_ref.pop("show_launch", None)
            settings_process_ref.pop("first_run_wizard", None)
            settings_process_ref.pop("launched", None)
            settings_process_ref.pop("stdout_buffer", None)
        process.deleteLater()

    def on_settings_process_finished(process):
        should_quit = (
            settings_process_ref.get("process") is process
            and settings_process_ref.get("show_launch", False)
            and settings_process_ref.get("first_run_wizard", False)
            and not settings_process_ref.get("launched", False)
        )
        clear_settings_process(process)
        if should_quit:
            quit_all()

    def handle_open_settings_request(line: str):
        parts = line.split("\t")
        target = parts[1].strip() if len(parts) >= 2 else "main"
        character = parts[2].strip() if len(parts) >= 3 else ""
        launch_settings_process(
            show_launch=False,
            start_on_costumes=target == "costumes",
            costume_character=character,
        )

    def launch_settings_process(show_launch=True, start_on_costumes=False, costume_character=""):
        existing = settings_process_ref.get("process")
        if existing is not None and existing.state() != QProcess.ProcessState.NotRunning:
            if start_on_costumes:
                broadcast_ipc_line(f"SHOW_COSTUMES\t{costume_character}")
            else:
                broadcast_ipc_line("FOCUS_SETTINGS")
            return
        cfg.load()
        current_char = costume_character if start_on_costumes and costume_character else cfg.get("character", char)
        current_costume = cfg.get("costume", costume)
        # ``show_launch`` is used only by the startup no-model path. Avoid a
        # second synchronous model scan here; the settings process performs its
        # own authoritative scan before constructing the model UI.
        first_run_wizard = bool(show_launch)
        process = QProcess(app)
        program, arguments = process_program_and_args(BASE_DIR, "settings_process.py", [
            "--character", current_char,
            "--costume", current_costume,
            "--fps", str(cfg.get("fps", 120)),
            "--opacity", str(cfg.get("opacity", 1.0)),
            "--vsync", "1" if cfg.get("vsync", True) else "0",
            "--show-launch", "1" if show_launch else "0",
            "--start-on-costumes", "1" if start_on_costumes else "0",
            "--first-run-wizard", "1" if first_run_wizard else "0",
            "--receipt-stdin",
        ])
        process.setProgram(program)
        process.setArguments(arguments)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        process.readyReadStandardOutput.connect(lambda p=process: _read_settings_process_output(p))
        process.readyReadStandardError.connect(lambda p=process: _read_process_error(p))
        process.finished.connect(lambda *args, p=process: on_settings_process_finished(p))
        settings_process_ref["process"] = process
        settings_process_ref["show_launch"] = show_launch
        settings_process_ref["first_run_wizard"] = first_run_wizard
        settings_process_ref["launched"] = False
        settings_process_ref["stdout_buffer"] = ""
        process.setWorkingDirectory(BASE_DIR)
        process.start()

    from bandori_ui.native_pet_services import NativePetServices
    native_services_ref["services"] = NativePetServices(
        app, cfg, mgr, broadcast_ipc_line, handle_open_settings_request,
    )
    native_services_ref["services"].screen_conditions_changed.connect(screen_conditions_changed)

    model_valid = bool(
        char and costume
        and char in mgr.characters
        and mgr.get_model_json_path(char, costume)
    )
    has_configured_models = bool(configured_models())

    try:
        cleanup_stale_runtime_locks(BASE_DIR)
    except Exception as exc:
        print(f"Stale runtime lock cleanup failed: {exc}")

    def plugin_config_get(payload):
        data = payload if isinstance(payload, dict) else {}
        cfg.load()
        key = str(data.get("key", "") or "")
        return cfg.get(key, data.get("default"))

    def plugin_config_set(payload):
        from plugin_system.redaction import is_sensitive_key
        data = payload if isinstance(payload, dict) else {}
        key = str(data.get("key", "") or "")
        if not key:
            raise ValueError("config.set requires a key")
        sensitive = is_sensitive_key(key)
        before = plugin_supervisor.dispatch_event("config.write.before", {
            "key": key,
            "value": {"__bandoripet_secret_value__": True} if sensitive else data.get("value"),
        })
        if before.get("cancelled"):
            return {"ok": False, "cancelled": True, "reason": before.get("reason", "")}
        patched = before.get("payload", {})
        candidate_key = str(patched.get("key", key))
        patched_key = key if sensitive or is_sensitive_key(candidate_key) else candidate_key
        patched_value = data.get("value") if sensitive else patched.get("value")
        cfg.load()
        cfg.set(patched_key, patched_value)
        saved = cfg.save()
        plugin_supervisor.notify_event(
            "config.written", {"key": patched_key, "saved": bool(saved)}
        )
        return {"ok": bool(saved)}

    runtime_controller.bind(
        quit=quit_all,
        open_chat=launch_chat_process,
        open_settings=lambda: launch_settings_process(show_launch=False),
        reload_pets=lambda: launch_pet(persist_config=False),
        broadcast_ipc=broadcast_ipc_line,
        configured_models=configured_models,
    )
    plugin_supervisor.register_service("app.info", lambda _payload: {
        "name": APP_NAME,
        "version": APP_VERSION,
        "safe_mode": safe_mode,
        "component": "main",
        "plugin_api": "1.0",
    })
    plugin_supervisor.register_service("config.get", plugin_config_get, permission="config.read")
    plugin_supervisor.register_service("config.set", plugin_config_set, permission="config.write")
    plugin_supervisor.register_service(
        "windows.open_chat", lambda _payload: launch_chat_process(), permission="chat.window"
    )
    plugin_supervisor.register_service(
        "windows.open_settings",
        lambda _payload: launch_settings_process(show_launch=False),
        permission="ui.settings",
    )
    plugin_supervisor.register_service(
        "pet.reload", lambda _payload: launch_pet(persist_config=False), permission="pet.control"
    )
    plugin_supervisor.register_service(
        "models.list", lambda _payload: configured_models(), permission="models.read"
    )
    plugin_supervisor.register_service(
        "ipc.broadcast",
        lambda payload: broadcast_ipc_line(str((payload or {}).get("line", "") or "")[:65535]),
        permission="ipc.raw",
    )
    plugin_supervisor.register_service(
        "reminders.reload",
        lambda _payload: (
            reminder_ref.get("scheduler").reload()
            if reminder_ref.get("scheduler") is not None else False
        ),
        permission="reminders.write",
    )
    plugin_supervisor.register_service(
        "app.quit", lambda _payload: QTimer.singleShot(0, quit_all), permission="app.quit"
    )

    native_plugin_loader = NativePluginLoader(
        "main",
        transport_factory=plugin_supervisor.local_transport,
        application=app,
        controller=runtime_controller,
        objects={
            "config": cfg,
            "model_manager": mgr,
            "tray": tray_ref,
            "ipc": ipc_ref,
        },
        safe_mode=safe_mode,
    )
    native_plugin_loader.load_all()

    init_tray()
    plugin_supervisor.contributions_changed.connect(refresh_plugin_tray_actions)
    refresh_plugin_tray_actions()
    init_ipc_server()

    # Start the visible UI as soon as the tray and IPC queues are ready. The
    # manager above has already performed the authoritative startup scan, so a
    # second scan and config rewrite only delay process creation.
    if has_configured_models or model_valid:
        pet_window_ref["char"] = char
        pet_window_ref["costume"] = costume
        pet_window_ref["vsync"] = cfg.get("vsync", True)
        launch_pet(persist_config=False, rescan_models=False)
    else:
        launch_settings_process(show_launch=True)

    def _handle_signal(_signum, _frame):
        QTimer.singleShot(0, quit_all)

    for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    # Qt's C++ event loop doesn't yield to Python often enough for pending
    # signals to fire; a no-op timer keeps the interpreter ticking so handlers
    # actually run when SIGTERM/SIGHUP arrives.
    signal_pump_timer = QTimer(app)
    signal_pump_timer.setInterval(100)
    signal_pump_timer.timeout.connect(lambda: None)
    signal_pump_timer.start()

    def apply_chat_attachment_retention():
        cfg.load()
        if not cfg.get("chat_attachment_auto_cleanup_enabled", False):
            return
        try:
            from bandori_chat.chat_attachment_manager import (
                clamp_attachment_retention_days,
                cleanup_chat_attachments,
            )

            cleanup_chat_attachments(clamp_attachment_retention_days(
                cfg.get("chat_attachment_retention_days", 30)
            ))
        except Exception as exc:
            print(f"Chat attachment cleanup failed: {exc}")

    attachment_cleanup_timer = QTimer(app)
    attachment_cleanup_timer.setInterval(6 * 60 * 60 * 1000)
    attachment_cleanup_timer.timeout.connect(apply_chat_attachment_retention)
    attachment_cleanup_timer.start()

    # ── Usage session tracking ─────────────────────────────────────────
    usage_session_ref = {"db": None, "session_id": None}

    def usage_db():
        db = usage_session_ref.get("db")
        if db is None:
            from bandori_core.database_manager import DatabaseManager

            db = DatabaseManager()
            usage_session_ref["db"] = db
        return db

    def start_usage_session():
        if usage_session_ref["session_id"] is None:
            usage_session_ref["session_id"] = usage_db().start_usage_session()

    def close_usage_db():
        db = usage_session_ref.get("db")
        if db is not None:
            db.close()
        usage_session_ref["db"] = None

    def end_usage_session():
        sid = usage_session_ref.get("session_id")
        if sid is not None:
            usage_db().end_usage_session(sid)
        close_usage_db()

    usage_heartbeat = QTimer(app)
    usage_heartbeat.setInterval(300_000)
    usage_heartbeat.timeout.connect(lambda: usage_db().heartbeat_usage_session(
        usage_session_ref["session_id"]))
    usage_heartbeat.start()

    app.aboutToQuit.connect(save_config)
    app.aboutToQuit.connect(notify_child_processes_shutdown)
    app.aboutToQuit.connect(stop_ai_status_server)
    app.aboutToQuit.connect(stop_chat_integration_server)
    app.aboutToQuit.connect(lambda: stop_napcat_adapter(force=True))
    app.aboutToQuit.connect(stop_reminder_scheduler)
    app.aboutToQuit.connect(close_chat_integration_db)
    app.aboutToQuit.connect(end_usage_session)
    app.aboutToQuit.connect(lambda: close_settings_process(force=False, wait=False))
    app.aboutToQuit.connect(lambda: close_chat_process(force=False, wait=False))
    app.aboutToQuit.connect(lambda: close_pet_processes(force=False, wait=False))
    app.aboutToQuit.connect(stop_ipc_server)

    def shutdown_plugins():
        try:
            plugin_supervisor.notify_event("app.shutdown", {"reason": "application_shutdown"})
        finally:
            native_plugin_loader.close()
            plugin_supervisor.close()

    app.aboutToQuit.connect(shutdown_plugins)

    def repair_windows_startup_command():
        try:
            from bandori_core.startup_manager import repair_startup_command

            repair_startup_command()
        except OSError:
            pass

    # Give the pet process first access to CPU and disk caches. These services
    # remain available shortly after launch without competing with first-frame
    # model loading.
    if sys.platform == "win32":
        from bandori_platform.capture_safety import install_resume_filter
        resume_filter = install_resume_filter(app, lambda: reminder_ref.get("scheduler") and reminder_ref["scheduler"].screen_resumed())
    QTimer.singleShot(750, init_ai_status_server)
    QTimer.singleShot(850, init_chat_integration_server)
    QTimer.singleShot(950, init_napcat_adapter)
    QTimer.singleShot(1050, lambda: reminder_ref.get("scheduler") or init_reminder_scheduler())
    QTimer.singleShot(1150, init_special_event_manager)
    QTimer.singleShot(1300, start_usage_session)
    QTimer.singleShot(1600, repair_windows_startup_command)
    QTimer.singleShot(2500, apply_chat_attachment_retention)
    if bool(cfg.get("companion_enabled", False)):
        QTimer.singleShot(1800, lambda: launch_chat_process(show=False))

    def start_plugins():
        plugin_supervisor.start_enabled_plugins()
        plugin_supervisor.mark_app_started({
            "safe_mode": safe_mode,
            "configured_models": len(configured_models()),
        })

    QTimer.singleShot(0, start_plugins)
    plugin_update_timer = QTimer(app)
    plugin_update_timer.setInterval(6 * 60 * 60 * 1000)
    plugin_update_timer.timeout.connect(plugin_supervisor.check_updates_async)
    plugin_update_timer.start()
    QTimer.singleShot(30_000, plugin_supervisor.check_updates_async)

    ret = app.exec()
    return ret

if __name__ == "__main__":
    sys.exit(main())
