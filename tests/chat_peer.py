"""Minimal Chat peer for portable late-registration and shutdown tests."""

from bandori_core.ipc_bus import attach_main_ipc_queues
from bandori_core.shared_memory_ipc import encode_ipc_envelope


class ChatPeer:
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
