"""Qt-side IPC transport for settings and offline compatibility commands."""
import json
import os
import sys

from bandori_core.ipc_bus import attach_main_ipc_queues, is_reliable_ipc_line
from bandori_core.shared_memory_ipc import encode_ipc_envelope


def settings_stdout_command(line):
    return line.startswith(("MODEL\t", "SETTINGS\t", "SCREEN_SETTINGS_QUERY\t")) or line in {"LAUNCH", "EXIT"}


class SettingsSender:
    def __init__(self, queues, peer, *, relaunch=False, attach=attach_main_ipc_queues, stdout=None):
        self.queues, self.peer, self.relaunch = queues, peer, relaunch
        self.attach, self.stdout = attach, stdout
        self.pending = []

    def flush(self):
        if not self.attach(self.queues):
            return False
        while self.pending:
            line = self.pending[0]
            reliable = is_reliable_ipc_line(line)
            queue = self.queues.get("reliable_inbound" if reliable else "inbound")
            if queue is None or not queue.publish(encode_ipc_envelope(self.peer, line, reliable=reliable)):
                return False
            self.pending.pop(0)
        return True

    def send(self, line):
        if self.relaunch and line.startswith("MODEL\t"):
            line += "\tRELAUNCH"
        if not (line.startswith("REGISTER\t") and line in self.pending):
            self.pending.append(line)
        if not self.flush() and settings_stdout_command(line):
            self.pending.remove(line)  # The command has exactly one outbound path.
            if self.stdout is None:
                stream = sys.stdout.buffer
                stream.write((line + "\n").encode("utf-8"))
                stream.flush()
            else:
                print(line, file=self.stdout, flush=True)


def read_settings_replies(fd, emit):
    """Read the owned settings return pipe, never a console or the global stdin buffer."""
    with os.fdopen(os.dup(fd), "rb") as stream:
        for raw in stream:
            if raw.startswith((b"SCREEN_SETTINGS_ACK\t", b"SCREEN_STATUS\t")):
                emit(raw.decode("utf-8").rstrip("\r\n"))


def deliver_screen_reply(window, line):
    kind, _, raw = line.partition("\t")
    if kind not in ("SCREEN_SETTINGS_ACK", "SCREEN_STATUS"):
        return False
    try:
        value = json.loads(raw)
    except ValueError:
        return True
    if isinstance(value, dict):
        if kind == "SCREEN_SETTINGS_ACK":
            window.accept_screen_receipt(value)
        else:
            window.apply_screen_status(value)
    return True
