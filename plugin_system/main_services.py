"""Main-process services exposed through the permission-checking plugin host."""
from PySide6.QtCore import QTimer

from bandori_core.app_info import APP_NAME, APP_VERSION
from plugin_system.redaction import SECRET_MARKER_KEY, is_sensitive_key


def register_main_services(supervisor, cfg, controller, reminder_ref, *, safe_mode):
    def plugin_config_get(payload):
        data = payload if isinstance(payload, dict) else {}
        cfg.load()
        key = str(data.get("key", "") or "")
        return cfg.get(key, data.get("default"))

    def plugin_config_set(payload):
        data = payload if isinstance(payload, dict) else {}
        key = str(data.get("key", "") or "")
        if not key:
            raise ValueError("config.set requires a key")
        sensitive = is_sensitive_key(key)
        before = supervisor.dispatch_event("config.write.before", {
            "key": key,
            "value": {SECRET_MARKER_KEY: True} if sensitive else data.get("value"),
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
        supervisor.notify_event(
            "config.written", {"key": patched_key, "saved": bool(saved)}
        )
        return {"ok": bool(saved)}

    supervisor.register_service("app.info", lambda _payload: {
        "name": APP_NAME,
        "version": APP_VERSION,
        "safe_mode": safe_mode,
        "component": "main",
        "plugin_api": "1.0",
    })
    supervisor.register_service("config.get", plugin_config_get, permission="config.read")
    supervisor.register_service("config.set", plugin_config_set, permission="config.write")
    supervisor.register_service(
        "windows.open_chat", lambda _payload: controller.call("open_chat"), permission="chat.window"
    )
    supervisor.register_service(
        "windows.open_settings",
        lambda _payload: controller.call("open_settings"),
        permission="ui.settings",
    )
    supervisor.register_service(
        "pet.reload", lambda _payload: controller.call("reload_pets"), permission="pet.control"
    )
    supervisor.register_service(
        "models.list", lambda _payload: controller.call("configured_models"), permission="models.read"
    )
    supervisor.register_service(
        "ipc.broadcast",
        lambda payload: controller.call("broadcast_ipc", str((payload or {}).get("line", "") or "")[:65535]),
        permission="ipc.raw",
    )
    supervisor.register_service(
        "reminders.reload",
        lambda _payload: (
            reminder_ref.get("scheduler").reload()
            if reminder_ref.get("scheduler") is not None else False
        ),
        permission="reminders.write",
    )
    supervisor.register_service(
        "app.quit", lambda _payload: QTimer.singleShot(0, lambda: controller.call("quit")), permission="app.quit"
    )


def shutdown_plugins(supervisor, native_loader):
    """Finish both plugin runtimes even on event or journal errors."""
    try:
        supervisor.notify_event("app.shutdown", {"reason": "application_shutdown"})
    finally:
        try:
            native_loader.close()
        finally:
            supervisor.close()
