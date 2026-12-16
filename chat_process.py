import argparse
import json
import os
import sys

from bandori_core.process_utils import (
    app_base_dir,
    app_icon_path,
    configure_frozen_runtime_paths,
    configure_debug_logging,
    ensure_taskbar_icon_identity,
    install_parent_death_watch,
    set_windows_app_user_model_id,
)
from wayland.environment import configure_native_wayland

configure_debug_logging()
configure_frozen_runtime_paths()
configure_native_wayland()

BASE_DIR = str(app_base_dir())
CHAT_ICON_PATH = os.path.join(BASE_DIR, "chat.ico")
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
os.environ.setdefault("QT_SCALE_FACTOR_ROUNDING_POLICY", "PassThrough")

from PySide6.QtCore import QLockFile, QRect, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QToolButton
from shiboken6 import isValid

from bandori_core.app_theme import apply_app_theme
from bandori_core.app_info import APP_NAME
from bandori_chat.chat_runtime import chat_lock_path
from chat_window import ChatWindow
from bandori_core.config_manager import ConfigManager
from bandori_core.ipc_bus import (
    ChatSubscription,
    send_ipc_message,
    start_ipc_heartbeat,
)
from bandori_core.i18n_manager import detect_system_language, set_language
from bandori_models.model_manager import ModelManager, models_dir_exists, prompt_download_model_resources
from bandori_tools.mcp_bridge import close_mcp_clients
from bandori_core.shared_memory_ipc import (
    decode_ipc_envelope,
    encode_ipc_envelope,
    make_peer_id,
)


def _parse_args():
    parser = argparse.ArgumentParser(description="Run the LLM chat window in an isolated process.")
    parser.add_argument("--character", required=True)
    parser.add_argument("--pet-x", type=int, required=True)
    parser.add_argument("--pet-y", type=int, required=True)
    parser.add_argument("--pet-w", type=int, required=True)
    parser.add_argument("--pet-h", type=int, required=True)
    parser.add_argument("--group-characters", default="")
    parser.add_argument("--start-private-chat", action="store_true")
    parser.add_argument("--headless", action="store_true")
    return parser.parse_args()


def _normalize_characters(characters, valid_characters: set[str], current_character: str = "") -> list[str]:
    result = []
    seen = set()
    if not isinstance(characters, list):
        characters = []
    for item in characters:
        character = str(item or "").strip()
        if not character or character in seen or character not in valid_characters:
            continue
        result.append(character)
        seen.add(character)
    if current_character and current_character in valid_characters and current_character not in seen:
        result.insert(0, current_character)
    return result


def _parse_group_characters(value: str, valid_characters: set[str], current_character: str) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return _normalize_characters(parsed, valid_characters, current_character)


def _send_ipc_line(line: str):
    send_ipc_message(line + "\n")


def _apply_settings_line(window, line: str, on_applied=None) -> bool:
    if not str(line or "").startswith("SETTINGS\t"):
        return False
    try:
        payload = json.loads(line.split("\t", 1)[1])
    except (IndexError, json.JSONDecodeError, TypeError):
        return False
    if isinstance(payload, list):
        from bandori_core.data_package import IMPORT_CONFIG_KEYS, public_profiles
        keys = [key for key in payload if isinstance(key, str) and key in IMPORT_CONFIG_KEYS]
        try:
            payload = window._cfg.saved_values(keys)
        except (OSError, ValueError) as exc:
            from bandori_core.process_utils import log_swallowed
            log_swallowed("chat.read_committed_settings", exc)
            return False
        if "llm_api_profiles" in payload:
            payload["llm_api_profiles"] = public_profiles(payload["llm_api_profiles"])
    if not isinstance(payload, dict):
        return False
    apply_settings = getattr(window, "apply_runtime_settings", None)
    if not callable(apply_settings):
        return False
    apply_settings(payload)
    if callable(on_applied):
        on_applied()
    return True


def focus_chat_window(window, character: str = ""):
    prepare_for_reopen = getattr(window, "prepare_for_reopen", None)
    if callable(prepare_for_reopen):
        prepare_for_reopen()
    if character:
        open_private_chat = getattr(window, "open_private_chat", None)
        if callable(open_private_chat):
            open_private_chat(character)
    if window.isMinimized():
        window.showNormal()
    else:
        window.show()
    window.raise_()
    window.activateWindow()


def _apply_app_icon(app: QApplication) -> QIcon:
    icon = QIcon(CHAT_ICON_PATH if os.path.isfile(CHAT_ICON_PATH) else app_icon_path())
    if not icon.isNull():
        app.setWindowIcon(icon)
    return icon


def main():
    os.chdir(BASE_DIR)
    args = _parse_args()

    cfg = ConfigManager()
    lang = cfg.get("language", "") or detect_system_language()
    set_language(lang)

    app_user_model_id = f"{APP_NAME}.Chat"
    ensure_taskbar_icon_identity(
        app_user_model_id, "BandoriPet Chat", BASE_DIR, icon_path=CHAT_ICON_PATH
    )
    # Keep chat separate from the tray app even if Windows cannot update the shortcut.
    set_windows_app_user_model_id(app_user_model_id)
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    except Exception:
        pass

    app = QApplication(sys.argv)
    from wayland.environment import verify_native_wayland_qpa

    verify_native_wayland_qpa(app)
    install_parent_death_watch(app)

    chat_lock = QLockFile(str(chat_lock_path()))
    if not chat_lock.tryLock(100):
        focus_request = f"FOCUS_CHAT\t{args.character}" if args.start_private_chat else "FOCUS_CHAT"
        _send_ipc_line(focus_request)
        return 0

    normal_window_mode = bool(cfg.get("chat_window_normal_window", False))

    if not normal_window_mode:
        import bandori_platform.macos_patch as macos_patch
        macos_patch.hide_dock_icon_if_needed()
    app.setApplicationName("BandoriPetChat")
    app.setApplicationDisplayName("BandoriPet Chat")
    app.setOrganizationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    chat_icon = _apply_app_icon(app)

    apply_app_theme(cfg.get("dark_theme", False))

    if not models_dir_exists():
        prompt_download_model_resources()
        return 0

    mgr = ModelManager(scan_models=False)
    valid_characters = set(mgr.characters)
    characters = _parse_group_characters(args.group_characters, valid_characters, args.character)
    if not characters:
        models = cfg.get("models", [])
        model_characters = []
        if isinstance(models, list):
            model_characters = [
                item.get("character", "")
                for item in models
                if isinstance(item, dict)
            ]
        characters = _normalize_characters(model_characters, valid_characters, args.character)

    window = ChatWindow(
        args.character, mgr, None, cfg,
        group_characters=characters if len(characters) > 1 else None,
        start_private_chat=args.start_private_chat,
    )
    window.setWindowIcon(chat_icon)
    window.action_triggered.connect(window.emit_action_for_ipc)
    window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    window.closed.connect(app.quit)

    from bandori_companion.companion_controller import CompanionController
    from bandori_companion.companion_server import CompanionServer

    companion_controller = CompanionController(window, cfg, window)
    window._companion_controller = companion_controller
    window.action_triggered.connect(
        lambda character_id, action: companion_controller.event_ready.emit(
            "action.play",
            {"characterId": character_id, "action": action},
            None,
        )
    )
    companion_server_ref = {"server": None, "port": None}
    startup_complete = False

    def sync_companion_runtime():
        try:
            cfg.load()
        except Exception:
            pass
        enabled = bool(cfg.get("companion_enabled", False))
        port = max(1024, min(65535, int(cfg.get("companion_port", 38474) or 38474)))
        window._companion_keepalive = enabled
        server = companion_server_ref.get("server")
        if server is not None:
            server.revalidate_clients()
        if server is not None and (not enabled or companion_server_ref.get("port") != port):
            server.stop()
            companion_server_ref["server"] = None
            companion_server_ref["port"] = None
            server = None
        if enabled and server is None:
            server = CompanionServer(companion_controller, cfg)
            companion_server_ref["server"] = server
            companion_server_ref["port"] = port
            server.start()
        if startup_complete and not enabled and not window.isVisible():
            QTimer.singleShot(0, window.request_immediate_shutdown)

    sync_companion_runtime()

    from plugin_system.bridge import PluginComponentBridge
    from plugin_system.native import NativePluginLoader

    plugin_bridge = PluginComponentBridge("chat", app)
    window._plugin_bridge = plugin_bridge

    def plugin_send_message(payload):
        data = payload if isinstance(payload, dict) else {}
        text = str(data.get("text", "") or "").strip()
        if not text:
            raise ValueError("chat.send requires non-empty text")
        window._input.setPlainText(text)
        QTimer.singleShot(0, window._send_message)
        return {"ok": True, "queued": True}

    plugin_bridge.register_service("chat.info", lambda _payload: {
        "character": window._character,
        "group": list(window._current_chat_members()),
        "busy": bool(window._generation_busy()),
    }, permission="chat.read")
    plugin_bridge.register_service("chat.send", plugin_send_message, permission="chat.send")
    plugin_bridge.register_service("chat.message.local", lambda payload: (
        window._show_local_assistant_message(str((payload or {}).get("text", "") or ""))
        or {"ok": True}
    ), permission="chat.write")
    plugin_bridge.register_service("chat.interrupt", lambda _payload: (
        window._interrupt_generation(clear_input=False) or {"ok": True}
    ), permission="chat.control")
    plugin_bridge.connect()

    def refresh_plugin_chat_actions():
        if not isValid(window):
            return
        controls = getattr(window, "_composer_controls", None)
        layout = controls.layout() if controls is not None and isValid(controls) else None
        if layout is None:
            return
        for button in getattr(window, "_plugin_chat_action_buttons", []):
            if not isValid(button):
                continue
            layout.removeWidget(button)
            button.deleteLater()
        buttons = []
        for contribution in plugin_bridge.contributions("ui", "chat_action"):
            spec = contribution.get("spec", {})
            if not isinstance(spec, dict):
                continue
            button = QToolButton(controls)
            button.setText(str(spec.get("glyph", spec.get("label", "P")) or "P")[:3])
            button.setToolTip(str(spec.get("label", contribution.get("id", "")) or ""))
            button.setEnabled(bool(spec.get("enabled", True)))

            def clicked(_checked=False, item=contribution):
                payload = {
                    "plugin_id": item.get("plugin_id", ""),
                    "component_id": item.get("id", ""),
                    "character": window._character,
                }
                result = plugin_bridge.dispatch_event("chat.action.before", payload)
                if not result.get("cancelled"):
                    plugin_bridge.notify_event("chat.action", result.get("payload", payload))

            button.clicked.connect(clicked)
            layout.insertWidget(max(0, layout.count() - 1), button)
            buttons.append(button)
        window._plugin_chat_action_buttons = buttons

    plugin_bridge.contributions_changed.connect(refresh_plugin_chat_actions)
    refresh_plugin_chat_actions()

    native_plugin_loader = NativePluginLoader(
        "chat",
        transport_factory=plugin_bridge.native_transport,
        application=app,
        controller=window,
        window=window,
        objects={"model_manager": mgr, "config": cfg},
    )
    native_plugin_loader.load_all()

    ipc_peer_id = make_peer_id("chat")
    subscription = ChatSubscription(ipc_peer_id, args.character)
    ipc = subscription.queues

    def focus_window(character: str = ""):
        focus_chat_window(window, character)

    last_interaction = None

    def report_interaction():
        nonlocal last_interaction
        state = (window.screen_interaction(), window._chat_user_key, window._character,
                 None if window._is_group_chat else window._conv_id)
        if state != last_interaction and ipc["reliable_inbound"].publish(
            encode_ipc_envelope(ipc_peer_id, "CHAT_INTERACTION\t" + json.dumps(state), reliable=True)
        ):
            last_interaction = state

    def read_shutdown_messages():
        if not subscription.attach():
            return False
        window.flush_screen_history()
        report_interaction()
        raw_lines = ipc["control"].read_available(max_messages=200)
        raw_lines += ipc["broadcast"].read_available(max_messages=200)
        for raw_line in raw_lines:
            envelope = decode_ipc_envelope(raw_line)
            if envelope.exclude_peer_id == ipc_peer_id:
                continue
            line = envelope.line
            if line == "SHUTDOWN":
                for timer in ipc_timers:
                    timer.stop()
                window.request_immediate_shutdown()
                break
            if line == "FOCUS_CHAT" or line.startswith("FOCUS_CHAT\t"):
                character = line.split("\t", 1)[1].strip() if "\t" in line else ""
                focus_window(character)
            if line.startswith("SCREEN_HISTORY\t"):
                try:
                    identity = json.loads(line.partition("\t")[2])
                except ValueError:
                    continue
                if isinstance(identity, dict):
                    window.refresh_screen_history(identity)
            if line.startswith("SETTINGS\t"):
                _apply_settings_line(window, line, sync_companion_runtime)
            if line.startswith("POKE_USER\t"):
                try:
                    window.handle_external_user_poke(json.loads(line.split("\t", 1)[1]))
                except Exception:
                    window.handle_external_user_poke({})
        return bool(raw_lines)

    def register_chat_window():
        nonlocal last_interaction
        if subscription.attach(heartbeat=True):
            last_interaction = None
            report_interaction()

    ipc_timers = start_ipc_heartbeat(app, register_chat_window, read_shutdown_messages)
    app.aboutToQuit.connect(lambda: [q.close() for q in ipc.values() if q is not None])
    app.aboutToQuit.connect(close_mcp_clients)
    app.aboutToQuit.connect(native_plugin_loader.close)
    app.aboutToQuit.connect(plugin_bridge.close)
    app.aboutToQuit.connect(lambda: companion_server_ref.get("server") and companion_server_ref["server"].stop())

    if not args.headless:
        window.show()
    startup_complete = True
    if args.headless:
        sync_companion_runtime()
    saved_x = cfg.get("chat_window_x")
    saved_y = cfg.get("chat_window_y")
    saved_w = cfg.get("chat_window_width")
    saved_h = cfg.get("chat_window_height")
    if None in (saved_x, saved_y, saved_w, saved_h):
        window.position_next_to_pet(QRect(args.pet_x, args.pet_y, args.pet_w, args.pet_h))

    ret = app.exec()
    chat_lock.unlock()
    return ret


if __name__ == "__main__":
    sys.exit(main())
