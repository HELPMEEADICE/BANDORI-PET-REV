import threading
import json
import time

from bandori_core.process_utils import ipc_server_name
from bandori_core.shared_memory_ipc import (
    SharedMemoryLineQueue,
    encode_ipc_envelope,
    make_peer_id,
    make_shared_memory_key,
    normalize_ipc_line,
)

_ipc_lock = threading.Lock()
_ipc_sender_id = make_peer_id("oneshot")
_ipc_inbound_queue = None
_ipc_reliable_inbound_queue = None

MAIN_IPC_SLOT_SIZE = 65536
MAIN_RELIABLE_INBOUND_SLOT_COUNT = 32
MAIN_RELIABLE_INBOUND_FALLBACK_SLOT_COUNTS = (16, 8)
MAIN_CONTROL_SLOT_COUNT = 8
MAIN_CONTROL_FALLBACK_SLOT_COUNTS = (4, 2)
RADIAL_SLOT_COUNT = 8
RADIAL_SLOT_SIZE = 32768
IPC_ACTIVE_POLL_INTERVAL_MS = 30
IPC_IDLE_POLL_INTERVAL_MS = 150
IPC_EMPTY_POLLS_BEFORE_IDLE = 20


class AdaptivePollInterval:
    """Back off a polling timer after a quiet period and wake it on activity."""

    __slots__ = (
        "active_interval_ms",
        "idle_interval_ms",
        "empty_polls_before_idle",
        "empty_polls",
    )

    def __init__(
        self,
        active_interval_ms: int = IPC_ACTIVE_POLL_INTERVAL_MS,
        idle_interval_ms: int = IPC_IDLE_POLL_INTERVAL_MS,
        empty_polls_before_idle: int = IPC_EMPTY_POLLS_BEFORE_IDLE,
    ):
        self.active_interval_ms = max(1, int(active_interval_ms))
        self.idle_interval_ms = max(self.active_interval_ms, int(idle_interval_ms))
        self.empty_polls_before_idle = max(1, int(empty_polls_before_idle))
        self.empty_polls = 0

    def observe(self, had_activity: bool) -> int:
        if had_activity:
            self.empty_polls = 0
            return self.active_interval_ms
        self.empty_polls = min(self.empty_polls + 1, self.empty_polls_before_idle)
        if self.empty_polls >= self.empty_polls_before_idle:
            return self.idle_interval_ms
        return self.active_interval_ms


def ipc_inbound_queue_key() -> str:
    return make_shared_memory_key(ipc_server_name(), "main-in")


def ipc_reliable_inbound_queue_key() -> str:
    return make_shared_memory_key(ipc_server_name(), "main-reliable-in")


def ipc_broadcast_queue_key() -> str:
    return make_shared_memory_key(ipc_server_name(), "main-out")


def ipc_control_queue_key() -> str:
    return make_shared_memory_key(ipc_server_name(), "main-control")


def is_control_ipc_line(line: str) -> bool:
    normalized = normalize_ipc_line(line)
    return normalized == "SHUTDOWN" or normalized.startswith((
        "SETTINGS\t",
        "SCREEN_STATUS\t",
        "SCREEN_HISTORY\t",
        "SCREEN_SETTINGS_ACK\t",
        "CHAT_INTERACTION\t",
        "NATIVE_MUSIC_SOURCE\t",
        "FOCUS_CHAT",
        "FOCUS_SETTINGS",
        "OPEN_CHAT",
        "SHOW_COSTUMES",
    ))


def is_reliable_ipc_line(line: str) -> bool:
    normalized = normalize_ipc_line(line)
    if normalized.startswith("NATIVE_CONTROL\t"):
        try:
            command = json.loads(normalized.split("\t", 1)[1])
        except (ValueError, IndexError):
            command = None
        if isinstance(command, dict) and command.get("command") == "music_scale":
            return False
    return is_control_ipc_line(normalized) or normalized.startswith((
        "REGISTER\t",
        "UNREGISTER\t",
        "SCREEN_SETTINGS_QUERY\t",
        "PEER_OFFLINE\t",
        "PEER_DRAG_END\t",
        "RADIAL_MENU_OPEN\t",
        "RADIAL_MENU_CLOSED\t",
        "MODEL\t",
        "LAUNCH",
        "EXIT",
        "OPEN_SETTINGS",
        "POKE_USER\t",
        "CHAT_EVENT\t",
        "REMINDER_EVENT\t",
        "NATIVE_EVENT\t",
        "NATIVE_CONTROL\t",
        "OUTFIT_DESCRIPTION\t",
    ))


def register_main_ipc_peer(ipc, line, peer_id, *, shutting_down, broadcast, settings):
    if not peer_id:
        return
    parts = line.split("\t")
    kind = parts[1].strip().upper() if len(parts) >= 2 else "UNKNOWN"
    character = parts[2].strip() if len(parts) >= 3 else ""
    with ipc["lock"]:
        peers = ipc["peers"]
        peer = peers.get(peer_id)
        new = peer is None
        if new:
            peer = peers[peer_id] = {}
        peer.update(kind=kind, character=character, last_seen=time.monotonic())
        if shutting_down:
            # REGISTER is sent after attaching at the tail. Answer the first such
            # handshake during drain, even for a peer known before shutdown.
            if kind not in {"CHAT", "SETTINGS", "PET"} or peer.get("shutdown_announced"):
                return

    if shutting_down:
        if broadcast("SHUTDOWN"):
            with ipc["lock"]:
                peer["shutdown_announced"] = True
    elif new:
        settings.replay()
        if kind == "SETTINGS":
            settings.replay_status()


def pet_characters_without_active_peers(removed_peers, active_peers) -> list[str]:
    active_pet_characters = {
        str(peer.get("character", "") or "").strip()
        for peer in active_peers
        if isinstance(peer, dict)
        and str(peer.get("kind", "") or "").upper() == "PET"
    }
    return sorted({
        character
        for peer in removed_peers
        if isinstance(peer, dict)
        and str(peer.get("kind", "") or "").upper() == "PET"
        if (character := str(peer.get("character", "") or "").strip())
        and character not in active_pet_characters
    })


def radial_command_queue_key(name: str) -> str:
    return make_shared_memory_key(name, "radial-cmd")


def radial_event_queue_key(name: str) -> str:
    return make_shared_memory_key(name, "radial-event")


def send_ipc_message(message: str) -> bool:
    if not message:
        return False
    with _ipc_lock:
        return _send_ipc_message_locked(message)


def _send_ipc_message_locked(message: str) -> bool:
    global _ipc_inbound_queue, _ipc_reliable_inbound_queue
    try:
        lines = [normalize_ipc_line(line) for line in str(message).splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            return False
        for line in lines:
            if is_reliable_ipc_line(line):
                if _ipc_reliable_inbound_queue is None or not _ipc_reliable_inbound_queue.is_attached():
                    _ipc_reliable_inbound_queue = SharedMemoryLineQueue.attach(
                        ipc_reliable_inbound_queue_key()
                    )
                if not _ipc_reliable_inbound_queue.publish(
                    encode_ipc_envelope(_ipc_sender_id, line, reliable=True)
                ):
                    return False
            else:
                if _ipc_inbound_queue is None or not _ipc_inbound_queue.is_attached():
                    _ipc_inbound_queue = SharedMemoryLineQueue.attach(ipc_inbound_queue_key())
                if not _ipc_inbound_queue.publish(encode_ipc_envelope(_ipc_sender_id, line)):
                    return False
        return True
    except Exception:
        if _ipc_inbound_queue is not None:
            _ipc_inbound_queue.close()
            _ipc_inbound_queue = None
        if _ipc_reliable_inbound_queue is not None:
            _ipc_reliable_inbound_queue.close()
            _ipc_reliable_inbound_queue = None
        return False


def attach_main_ipc_queues(ipc: dict) -> bool:
    try:
        if ipc.get("inbound") is None or not ipc["inbound"].is_attached():
            ipc["inbound"] = SharedMemoryLineQueue.attach(ipc_inbound_queue_key())
        if ipc.get("reliable_inbound") is None or not ipc["reliable_inbound"].is_attached():
            ipc["reliable_inbound"] = SharedMemoryLineQueue.attach(
                ipc_reliable_inbound_queue_key()
            )
        if ipc.get("broadcast") is None or not ipc["broadcast"].is_attached():
            ipc["broadcast"] = SharedMemoryLineQueue.attach(ipc_broadcast_queue_key())
        if ipc.get("control") is None or not ipc["control"].is_attached():
            ipc["control"] = SharedMemoryLineQueue.attach(ipc_control_queue_key())
        return True
    except Exception:
        for key in ("inbound", "reliable_inbound", "broadcast", "control"):
            queue = ipc.get(key)
            if queue is not None:
                queue.close()
            ipc[key] = None
        return False


class ChatSubscription:
    """Announce the actual control cursor, never an unattached oneshot sender."""

    def __init__(self, peer, character):
        self.queues = {}
        self._control = None
        self._register = encode_ipc_envelope(peer, f"REGISTER\tCHAT\t{character}", reliable=True)

    def attach(self, *, heartbeat=False):
        if not attach_main_ipc_queues(self.queues):
            return False
        control = self.queues["control"]
        if heartbeat or control is not self._control:
            if not self.queues["reliable_inbound"].publish(self._register):
                return False
            self._control = control
        return True


def start_ipc_heartbeat(app, send_heartbeat_fn, poll_fn):
    from PySide6.QtCore import QTimer

    poll_timer = QTimer(app)
    poll_state = AdaptivePollInterval()

    def poll_adaptively():
        interval = poll_state.observe(bool(poll_fn()))
        if poll_timer.interval() != interval:
            poll_timer.setInterval(interval)

    poll_timer.setInterval(poll_state.active_interval_ms)
    poll_timer.timeout.connect(poll_adaptively)
    poll_timer.start()
    heartbeat_timer = QTimer(app)
    heartbeat_timer.setInterval(3000)
    heartbeat_timer.timeout.connect(send_heartbeat_fn)
    heartbeat_timer.start()
    QTimer.singleShot(0, send_heartbeat_fn)
    return poll_timer, heartbeat_timer
