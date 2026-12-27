import threading

from bandori_core.mapped_memory import queue_file_path
from bandori_core.process_utils import ipc_server_name
from bandori_core.shared_memory_ipc import (
    SharedMemoryLineQueue,
    make_peer_id,
    make_shared_memory_key,
)

from bandori_core._pet_ipc import (
    NativeRouter as NativeRouter,
    NativeSender,
    is_control_ipc_line as is_control_ipc_line,
    is_reliable_ipc_line as is_reliable_ipc_line,
)

_ipc_lock = threading.Lock()
_ipc_sender_id = make_peer_id("oneshot")
_sender = None
_sender_session = None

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


def main_queue_paths():
    return [queue_file_path(key()) for key in (
        ipc_inbound_queue_key, ipc_reliable_inbound_queue_key,
        ipc_broadcast_queue_key, ipc_control_queue_key,
    )]


def close_ipc_sender():
    global _sender
    with _ipc_lock:
        if _sender is not None:
            _sender.close()
            _sender = None


def radial_command_queue_key(name: str) -> str:
    return make_shared_memory_key(name, "radial-cmd")


def send_ipc_message(message: str) -> bool:
    global _sender, _sender_session
    if not message:
        return False
    with _ipc_lock:
        try:
            session = ipc_server_name()
            if _sender is None or session != _sender_session:
                paths = [queue_file_path(ipc_inbound_queue_key()), queue_file_path(ipc_reliable_inbound_queue_key())]
                _sender = NativeSender(paths, _ipc_sender_id)
                _sender_session = session
            return _sender.send(str(message).splitlines())
        except (RuntimeError, OSError, ValueError):
            _sender = None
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
