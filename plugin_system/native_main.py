"""Objects available only inside an explicitly enabled native main extension."""
from __future__ import annotations

from collections.abc import Mapping
from threading import RLock

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtWidgets import QMenu

from .protocol import ProtocolError, RpcRemoteError


class PluginIpcView(Mapping):
    """Own independent cursors. Peers and session names come from the live router."""

    _lanes = {"inbound": "main-in", "reliable_inbound": "main-reliable-in",
              "outbound": "main-out", "control": "main-control"}

    def __init__(self, controller):
        self.controller = controller
        self.lock = RLock()
        self._queues = {}

    def __iter__(self):
        return iter(("peers", "lock", *self._lanes))

    def __len__(self):
        return len(self._lanes) + 2

    def __getitem__(self, key):
        if key == "lock":
            return self.lock
        if key == "peers":
            return self.controller.request("native.ipc")["peers"]
        lane = self._lanes[key]
        with self.lock:
            if key not in self._queues:
                from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, make_shared_memory_key
                session = self.controller.request("native.ipc")["session"]
                self._queues[key] = SharedMemoryLineQueue.attach(make_shared_memory_key(session, lane))
            return self._queues[key]

    def close(self):
        with self.lock:
            while self._queues:
                _, queue = self._queues.popitem()
                queue.close()


class RuntimeModels:
    """Reuse the Qt metadata reader with a catalog supplied by Rust on first use."""

    def __init__(self, controller):
        self._controller = controller
        self._manager = None

    def __getattr__(self, name):
        if self._manager is None:
            from bandori_models.model_manager import ModelManager

            controller = self._controller

            class Manager(ModelManager):
                def rescan(self):
                    self.__dict__.update(vars(type(self)()))

                def _discover(self, *, keys_only):
                    catalog = controller.request("native.models")
                    self._model_paths.clear()
                    self._character_images.clear()
                    for character, costumes in catalog.items():
                        self._characters.setdefault(character, {})["costumes"] = costumes
                        if not keys_only:
                            self._model_paths.update(
                                ((character, item["id"]), item["path"]) for item in costumes
                            )

            self._manager = Manager()
        return getattr(self._manager, name)


class _TrayMenu(QMenu):
    changed = Signal()

    def actionEvent(self, event):
        super().actionEvent(event)
        if event.type() in (QEvent.Type.ActionAdded, QEvent.Type.ActionRemoved, QEvent.Type.ActionChanged):
            self.changed.emit()


class Tray(dict):
    """Keep Qt action callbacks in this process. Rust draws the actual tray."""

    def __init__(self, controller, api):
        self._controller = controller
        self._api = api
        menu = _TrayMenu()
        actions = []
        for label, operation in (("Chat", "open_chat"), ("Settings", "open_settings"), ("Exit", "quit")):
            action = menu.addAction(label)
            action.triggered.connect(lambda _checked=False, op=operation: controller.call(op))
            actions.append(action)
        super().__init__(menu=menu, actions=actions, plugin_actions=[])
        self._timer = QTimer(menu)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._sync)
        menu.changed.connect(self._timer.start)
        self._commands = {}
        self._sequence = 0
        self._subscription = None

    def showMessage(self, title, text, *_args):
        return bool(self._controller.request(
            "native.tray.notify", {"title": str(title), "text": str(text)}
        ).get("ok"))

    def _invoke(self, data):
        if data.get("plugin_id") == self._api.plugin_id:
            action = self._commands.get(data.get("component_id"))
            if action is not None and action.isVisible() and action.isEnabled():
                action.trigger()

    def _sync(self):
        actions = [item for item in self["menu"].actions()
                   if item not in self["actions"] and not item.isSeparator() and item.isVisible()]
        try:
            if actions and not self._subscription:
                self._subscription = self._api.events.on("tray.action", self._invoke)
            for key, item in tuple(self._commands.items()):
                if item not in actions:
                    self._api.ui.remove(key)
                    del self._commands[key]
            for item in actions:
                key = next((key for key, current in self._commands.items() if current is item), None)
                spec = {"label": item.text(), "enabled": item.isEnabled()}
                if key:
                    self._api.ui.update(key, spec)
                else:
                    self._sequence += 1
                    key = f"native-main-{self._sequence}"
                    self._api.ui.register({"location": "tray", "id": key, **spec})
                    self._commands[key] = item
            self["plugin_actions"] = actions
        except (ProtocolError, RpcRemoteError):
            # Disconnect and shutdown invalidate the entire registration set.
            if self._controller.bridge.available:
                raise

    def close(self):
        self._timer.stop()
        self._commands.clear()
        self["menu"].deleteLater()


class MainObjects:
    def __init__(self, controller):
        self.controller = controller
        self.ipc = PluginIpcView(controller)
        self.models = RuntimeModels(controller)
        self.trays = []

    def create(self, api):
        tray = Tray(self.controller, api)
        self.trays.append(tray)
        return {"model_manager": self.models, "tray": tray, "ipc": self.ipc}

    def close(self):
        for tray in self.trays:
            tray.close()
        self.trays.clear()
        self.ipc.close()
