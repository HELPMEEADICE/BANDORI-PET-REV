"""Qt subscriber and owner of the Rust session. No transport work runs here."""
import atexit
from collections.abc import Mapping
import logging
import threading

from PySide6.QtCore import QObject, Qt, Signal

from bandori_core.ipc_bus import (
    NativeRouter, close_ipc_sender, ipc_broadcast_queue_key, ipc_control_queue_key,
    ipc_inbound_queue_key, ipc_reliable_inbound_queue_key, main_queue_paths,
)
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, make_peer_id


# POSITION_READY is a capability transition, not a subscription to motion.
BUSINESS_TOPICS = (
    "SETTINGS", "MODEL", "LAUNCH", "EXIT", "SCREEN_SETTINGS_QUERY", "OPEN_SETTINGS",
    "OUTFIT_DESCRIPTION", "NATIVE_EVENT", "CHAT_INTERACTION", "CONVERSATION_LEFT",
    "PEER_OFFLINE", "POSITION_READY",
)


def business_topics(config):
    topics = list(BUSINESS_TOPICS)
    if config.get("compact_ai_window_enabled", False):
        topics.extend(("POKE_USER", "REMINDER_EVENT"))
        if config.get("ai_event_overlay_enabled", True):
            topics.append("AI_EVENT")
        if config.get("chat_integration_overlay_enabled", True):
            topics.append("CHAT_EVENT")
    return topics


class PluginIpcView(Mapping):
    """Native plugin compatibility. A plugin never takes the router's cursor."""

    _keys = {"inbound": ipc_inbound_queue_key, "reliable_inbound": ipc_reliable_inbound_queue_key,
             "outbound": ipc_broadcast_queue_key, "control": ipc_control_queue_key}

    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.RLock()
        self._queues = {}

    def __iter__(self):
        return iter(("peers", "lock", *self._keys) if self.owner.router else ("peers", "lock"))

    def __len__(self):
        return 2 + (len(self._keys) if self.owner.router else 0)

    def __getitem__(self, key):
        with self.lock:
            router = self.owner.router
            if key == "lock":
                return self.lock
            if key == "peers":
                return {peer: dict(kind=kind, character=char, shutdown_announced=sent)
                        for peer, kind, char, sent in router.peers()} if router else {}
            if not router:
                raise KeyError(key)
            if key not in self._queues:
                self._queues[key] = SharedMemoryLineQueue.attach(self._keys[key]())
            return self._queues[key]

    def close(self):
        with self.lock:
            for name, queue in self._queues.items():
                try:
                    queue.close()
                except Exception:
                    logging.exception("Failed to close plugin IPC queue %s", name)
            self._queues.clear()


class MainIpc(QObject):
    available = Signal()

    def __init__(self, app):
        super().__init__(app)
        self.router = None
        self.plugins = PluginIpcView(self)
        self._listener = None
        self._connection = None

    def start(self, on_available, config):
        if self.router is not None:
            raise RuntimeError("IPC session already started")
        router = NativeRouter(main_queue_paths(), make_peer_id("main"), business_topics(config))
        self.router = router

        def dispatch():
            if self.router is router:  # Discard queued notices from the previous generation.
                on_available()

        def listen():
            # Rust releases the GIL and latches one notification until drain().
            # The UI always takes its own snapshot, including on child exit.
            while router.wait_ready():
                self.available.emit()

        try:
            self._connection = self.available.connect(dispatch, Qt.ConnectionType.QueuedConnection)
            listener = threading.Thread(name="IPC business events", target=listen, daemon=True)
            listener.start()
            self._listener = listener
            atexit.register(self.close)
        except Exception:
            # main retries with a fresh session name. Release the old mappings
            # and queued connection even if the thread never started.
            self.close()
            raise

    def close(self):
        if self.router is None:
            return
        atexit.unregister(self.close)
        with self.plugins.lock:
            router, self.router = self.router, None
            self.plugins.close()
        router.close()
        if self._listener is not None:
            self._listener.join()
            self._listener = None
        if self._connection is not None:
            self.available.disconnect(self._connection)
            self._connection = None
        close_ipc_sender()

    def position(self, instance):
        if self.router is not None:
            return self.router.position(instance)

    def sync(self):
        if self.router is not None:
            try:
                # Child exit only needs the reliable ingress tail. A paused
                # transient writer or output reader cannot delay that barrier.
                self.router.sync_settings()
            except RuntimeError:
                logging.exception("Failed to synchronize IPC before child exit")

    def drain(self):
        return self.router.drain() if self.router is not None else []
