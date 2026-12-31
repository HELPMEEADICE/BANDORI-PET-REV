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
from .protocol import ProtocolError, RpcRemoteError


class Controller:
    _main_services = {
        "quit": "app.quit",
        "open_chat": "windows.open_chat",
        "open_settings": "windows.open_settings",
        "reload_pets": "pet.reload",
        "configured_models": "models.list",
        "broadcast_ipc": "ipc.broadcast",
    }

    # Present only this component's API. Rust checks the authenticated
    # component again for every request, even direct calls to request().
    _component_services = {
        "main": _main_services,
        "pet": {name: name for name in ("pet.info", "pet.visibility.set")},
        "chat": {
            "open_chat": "windows.open_chat",
            **{name: name for name in ("chat.info", "chat.send", "chat.message.local", "chat.interrupt")},
        },
        "radial": {"show_payload": "radial.show_payload", "close_menu": "radial.close_menu"},
    }

    def __init__(self, bridge: PluginComponentBridge, component: str):
        self.bridge = bridge
        self._services = self._component_services[component]
        self._local = {}

    def bind(self, **operations):
        self._local.update({key: fn for key, fn in operations.items() if callable(fn)})

    def operations(self) -> tuple[str, ...]:
        return tuple(sorted(self._services.keys() | self._local.keys()))

    def request(self, name: str, payload: dict | None = None):
        return self.bridge.call(
            "component.native.operation",
            {"operation": name, "payload": payload or {}},
            timeout_ms=4_000,
        )

    def call(self, operation: str, *args, **kwargs):
        if operation in self._local:
            return self._local[operation](*args, **kwargs)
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
        self.seen: dict[str, Any] = {}

    def load(self):
        self.changes.clear()
        self.seen.clear()

    def get(self, key, default=None):
        if key in self.changes:
            return self.changes[key]
        value = self.controller.request("config.get", {"key": key})
        # Missing keys compare as JSON null, not as a caller's fallback.
        self.seen[key] = value
        return default if value is None else value

    def set(self, key, value):
        self.changes[str(key)] = value

    def update(self, changes):
        self.changes.update(changes)

    def saved_values(self, keys, *, first_run_defaults=False):
        return {key: self.controller.request("config.get", {"key": key}) for key in keys}

    def adopt_committed(self, patch):
        self.seen.update(patch)
        for key in patch:
            self.changes.pop(key, None)

    def flush_save(self):
        """A successful save already includes the host's write receipt."""

    def save(self, *, patch=None):
        changes = dict(self.changes if patch is None else patch)
        if not changes:
            return True
        expected = {key: self.seen[key] for key in changes if key in self.seen}
        try:
            result = self.controller.request("native.config.patch", {"changes": changes, "expected": expected})
        except (ProtocolError, RpcRemoteError):
            return False
        if not isinstance(result, dict) or not result.get("ok"):
            return False
        self.adopt_committed(changes)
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
        self.controller = Controller(self.bridge, component)
        self.main_component = component == "main"
        self.retiring = False

    def quit(self):
        # Legacy main plugins used host.application.quit() to request an app exit.
        try:
            if self.main_component and not self.retiring and self.bridge.available:
                self.controller.call("quit")
        except (ProtocolError, RpcRemoteError):
            if not self.retiring and self.bridge.available:
                raise
        finally:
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
    main_objects = None
    objects = {}
    if component == "main":
        from .native_main import MainObjects
        main_objects = MainObjects(controller)
        objects["config"] = Configuration(controller)
    elif component == "radial":
        objects.update(show_payload=controller.show_payload, close_menu=controller.close_menu)
    loader = NativePluginLoader(
        component,
        application=app,
        controller=controller.show_payload if component == "radial" else controller,
        window=window,
        objects=objects,
        object_factory=main_objects.create if main_objects else None,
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
            try:
                if main_objects:
                    main_objects.close()
            finally:
                bridge.close()
