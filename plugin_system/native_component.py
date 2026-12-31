"""Compatibility process for explicitly enabled native Python extensions.

Rust owns the application and the actual desktop windows. Legacy controller
calls are forwarded over the authenticated component connection. Settings
widget factories still run inside the original settings process.
"""
from __future__ import annotations

import sys
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from bandori_core.process_utils import install_parent_death_watch

from .bridge import PluginComponentBridge
from .native import NativePluginLoader


class Controller:
    _services = {
        "quit": "app.quit",
        "open_chat": "windows.open_chat",
        "open_settings": "windows.open_settings",
        "reload_pets": "pet.reload",
        "configured_models": "models.list",
        "broadcast_ipc": "ipc.broadcast",
    }

    def __init__(self, bridge: PluginComponentBridge):
        self.bridge = bridge

    def operations(self) -> tuple[str, ...]:
        return tuple(self._services)

    def request(self, name: str, payload: dict | None = None):
        return self.bridge.call(
            "component.native.operation",
            {"operation": name, "payload": payload or {}},
            timeout_ms=4_000,
        )

    def call(self, operation: str, *args, **kwargs):
        name = self._services[operation]
        if operation == "broadcast_ipc":
            kwargs["line"] = str(args[0] if args else kwargs.get("line", ""))
        elif operation == "open_chat" and args:
            kwargs["show"] = bool(args[0])
        return self.request(name, kwargs)

    def show_payload(self, payload: dict):
        return self.request("radial.show_payload", payload)

    def close_menu(self, character_id: str | None = None):
        return self.request("radial.close_menu", {"character_id": character_id or ""})


class Configuration:
    def __init__(self, controller: Controller):
        self.controller = controller
        self.changes: dict[str, Any] = {}

    def load(self):
        self.changes.clear()

    def get(self, key, default=None):
        if key in self.changes:
            return self.changes[key]
        return self.controller.request("config.get", {"key": key, "default": default})

    def set(self, key, value):
        self.changes[str(key)] = value

    def save(self):
        for key, value in tuple(self.changes.items()):
            result = self.controller.request("config.set", {"key": key, "value": value})
            if not isinstance(result, dict) or not result.get("ok"):
                return False
            self.changes.pop(key, None)
        return True


class PetWindow:
    """Expose pet operations through the running Rust window."""

    def __init__(self, controller: Controller):
        self.controller = controller

    def _bring_to_front(self, force=False):
        return self.controller.request("pet.visibility.set", {"visible": True, "force": bool(force)})

    def show(self):
        return self._bring_to_front()

    def hide(self):
        return self.controller.request("pet.visibility.set", {"visible": False})


class ComponentApp(QApplication):
    def __init__(self, component: str):
        super().__init__(sys.argv)
        self.setQuitOnLastWindowClosed(False)
        self.bridge = PluginComponentBridge(f"native:{component}", self)
        self.controller = Controller(self.bridge)
        self.main_component = component == "main"
        self.retiring = False

    def quit(self):
        # Legacy main plugins used host.application.quit() to request an app exit.
        if self.main_component and not self.retiring and self.bridge.available:
            self.bridge.notify("component.native.operation", {"operation": "app.quit", "payload": {}})
        self.stop()

    def stop(self, _params=None):
        self.retiring = True
        super().quit()


def run_component(component: str) -> int:
    app = ComponentApp(component)
    install_parent_death_watch(app, on_parent_death=app.stop)
    bridge, controller = app.bridge, app.controller
    if not bridge.connect() or bridge.peer is None:
        raise RuntimeError("The native plugin component could not authenticate")
    bridge.peer.register_handler("plugin.shutdown", app.stop)
    bridge.connected_changed.connect(lambda connected: None if connected else app.stop())
    window = PetWindow(controller) if component == "pet" else None
    objects = {
        "config": Configuration(controller),
        "configured_models": lambda: controller.call("configured_models"),
        "ipc": bridge,
        "show_payload": controller.show_payload,
        "close_menu": controller.close_menu,
    }
    loader = NativePluginLoader(
        component,
        application=app,
        controller=controller.show_payload if component == "radial" else controller,
        window=window,
        objects=objects,
        transport_factory=bridge.native_transport,
    )

    def activate():
        if loader.load_all() and bridge.available:
            bridge.notify("component.native.ready", {})
        else:
            app.stop()

    QTimer.singleShot(0, activate)
    try:
        return app.exec()
    finally:
        try:
            loader.close()
        finally:
            bridge.close()
