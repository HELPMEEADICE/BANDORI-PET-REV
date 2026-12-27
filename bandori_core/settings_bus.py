import json
import os
import sys
import time

from bandori_core.ipc_bus import attach_main_ipc_queues, is_reliable_ipc_line, send_ipc_message
from bandori_core.shared_memory_ipc import encode_ipc_envelope, make_peer_id
from bandori_core.process_utils import log_swallowed
from bandori_core.proactive_care_policy import PROACTIVE_CARE_POLICY_CONFIG_KEY, editable_care_policy
from bandori_platform.screen_awareness_config import normalize_screen_patch


def publish_settings(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    try:
        payload = json.dumps(data, ensure_ascii=False)
        return send_ipc_message(f"SETTINGS\t{payload}\n") is not False
    except Exception as exc:
        log_swallowed("settings_bus.publish_settings", exc)
        return False


def settings_stdout_command(line):
    return line.startswith(("MODEL\t", "SETTINGS\t", "SCREEN_SETTINGS_QUERY\t")) or line in {"LAUNCH", "EXIT"}


def settings_stdout_lines(buffer, chunk):
    """Frame bytes per child before decoding, including UTF-8 split across reads."""
    start = 0
    while (end := chunk.find(b"\n", start)) >= 0:
        buffer.extend(chunk[start:end])
        try:
            line = buffer.decode("utf-8").rstrip("\r")
        except UnicodeDecodeError as exc:
            log_swallowed("invalid settings stdout line", exc)
            line = ""
        buffer.clear()
        start = end + 1
        if line:
            yield line
    buffer.extend(chunk[start:])


class SettingsIngress:
    """One owner-issued generation for both the child's pipe and its queue envelopes."""

    _prefix = "owned-settings"

    def __init__(self, dispatch, read_batch, quit_wizard, *, notify_exit=None):
        self._notify_exit = notify_exit
        self._again = False
        self._dispatch = dispatch
        self._read_batch = read_batch
        self._quit_wizard = quit_wizard
        self.process = self._ended = None
        self._peer = None
        self._polling = False

    def bind(self, process, *, first_run):
        self.process = process
        self._ended = None
        self.first_run = first_run
        self._launched = False
        self._buffer = bytearray()
        self._peer = make_peer_id(self._prefix)
        return self._peer

    def receive(self, line, peer):
        if peer != self._peer:
            if peer.startswith(self._prefix + "-") or not line.startswith("SETTINGS\t"):
                return
        if line == "LAUNCH":
            self._launched = True
        self._dispatch(line, peer)

    def read_stdout(self, process):
        chunk = bytes(process.readAllStandardOutput())
        if process is self.process:
            peer = self._peer
            for line in settings_stdout_lines(self._buffer, chunk):
                if settings_stdout_command(line):
                    self.receive(line, peer)

    def finished(self, process):
        if self.process is process:
            if self._notify_exit:
                self._notify_exit(self._peer)
            else:
                self.drained(self._peer)

    def drained(self, peer):
        if peer == self._peer and self.process is not None:
            self._ended = self.process
            self.poll()

    def poll(self):
        # A nested Qt event loop may deliver finished halfway through dispatching a
        # batch already removed from the ring. Finish that batch first, then take
        # one post-exit snapshot (settings commands all fit in the reliable ring).
        if self._polling:
            # A second queued notification can arrive inside a nested dialog.
            self._again = True
            return False
        self._polling = True
        activity = False
        try:
            while True:
                self._again = False
                ended = self._ended
                activity |= bool(self._read_batch())
                if ended is not None and ended is self.process:
                    quit_wizard = self.first_run and not self._launched
                    self.process = self._peer = self._ended = None
                    if quit_wizard:
                        self._quit_wizard()
                if self._ended is None and not self._again:
                    return activity
        finally:
            self._polling = False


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
    """Read the owned QProcess return pipe, never a console or the global stdin buffer."""
    with os.fdopen(os.dup(fd), "rb") as stream:
        for raw in stream:
            if raw.startswith((b"SCREEN_SETTINGS_ACK\t", b"SCREEN_STATUS\t")):
                emit(raw.decode("ascii").rstrip("\r\n"))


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


def commit_settings_patch(cfg, patch, **save_options):
    # Stage nothing in the live config. The native writer merges and commits
    # under one lock; only its returned document becomes the runtime snapshot.
    if not cfg.save(patch=patch, **save_options):
        return False
    if PROACTIVE_CARE_POLICY_CONFIG_KEY in patch:
        patch[PROACTIVE_CARE_POLICY_CONFIG_KEY] = editable_care_policy(cfg.get(PROACTIVE_CARE_POLICY_CONFIG_KEY))
    return True


class SettingsRelay:
    """Main GUI-thread owner of the replayable snapshot, never of a pending command."""

    def __init__(self, broadcast):
        self._broadcast = broadcast
        self.latest_settings_line = ""
        self.status = {}
        self._epoch = time.monotonic_ns()
        self._operation = self._revision = 0
        self._receipt_seq = 0
        self._last_import = (0, "")
        self._round = None
        self._round_revision = -1
        self._superseded = False
        self._command = ""
        self._receipts = {}

    def _status(self, code, next_at):
        self._revision += 1
        self.status = dict(epoch=self._epoch, request=self._operation, revision=self._revision,
                           operation=self._command, code=code, next_at=next_at)
        self.replay_status()

    def replay_status(self):
        if self.status:
            self._broadcast("SCREEN_STATUS\t" + json.dumps(self.status))

    def round_status(self, state):
        identity = state["epoch"], state["request"]
        if self._round != identity:
            if self._round is not None and identity < self._round:
                return
            self._round = identity
            self._round_revision = -1
            if not (self._superseded and state["request"] == 0):
                self._superseded = False
                self._operation += 1
                self._command = getattr(self, "_dispatch_command", "")
        if state["revision"] <= self._round_revision:
            return
        self._round_revision = state["revision"]
        if not self._superseded:
            self._status(state["code"], state["next_at"])

    def _operation_status(self, operation, code):
        self._superseded = True
        self._operation += 1
        self._command = operation
        self._status(code, self.status.get("next_at", ""))

    def replay(self):
        if self.latest_settings_line:
            self._broadcast(self.latest_settings_line)

    def query(self, operation):
        if operation == "status":
            self.replay_status()
        elif operation in self._receipts:
            self._broadcast(self._receipts[operation])

    def accept(self, payload, apply, test, source_peer_id="", *, apply_import=None):
        if not isinstance(payload, dict):
            return False
        run_test = payload.pop("screen_awareness_test_requested", False)
        operation = payload.pop("screen_settings_operation", "")
        if not isinstance(operation, str):
            return False
        if operation and operation in self._receipts:
            self.query(operation)
            return False  # Already handled. Never dispatch this command twice.

        def acknowledge(ok, reason=None):
            if len(self._receipts) >= 128:
                del self._receipts[next(iter(self._receipts))]
            self._receipts[operation] = "SCREEN_SETTINGS_ACK\t" + json.dumps({
                "operation": operation, "accepted": ok, "epoch": self._epoch, "sequence": self._receipt_seq,
                **({"reason": reason} if reason else {}),
            })
            self.query(operation)

        if operation:
            self._receipt_seq += 1
        if operation.startswith("import:"):
            # Both IPC and the stdout fallback can deliver commands. A delayed
            # older import must not overwrite a newer confirmed package.
            from bandori_core.data_package import IMPORT_CONFIG_KEYS, import_fields
            try:
                fields = import_fields(payload, IMPORT_CONFIG_KEYS)
            except ValueError:
                acknowledge(False, "rejected")
                return False
            payload.clear()
            payload.update(fields)
            stamp, _, nonce = operation[7:].partition(":")
            order = (int(stamp), nonce) if stamp.isascii() and stamp.isdigit() and len(stamp) <= 20 else (0, "")
            if run_test or not payload or not nonce or order <= self._last_import or order[0] > time.perf_counter_ns():
                acknowledge(False, "rejected")
                return False
            self._last_import = order
            if apply_import is not None:
                apply = apply_import
        normalize_screen_patch(payload)
        if not apply(payload):
            if operation or run_test:
                self._operation_status(operation, "save_failed")
            if operation:
                acknowledge(False, "save_failed")
            return False
        # Imports contain only known persisted keys. Notify once, independent of
        # value size; each process already has access to the committed document.
        update = list(payload) if operation.startswith("import:") else payload
        self.latest_settings_line = "SETTINGS\t" + json.dumps(update, ensure_ascii=False)
        self._broadcast(self.latest_settings_line, exclude_peer_id=source_peer_id)
        if operation:
            acknowledge(True)
        if run_test:
            self._dispatch_command = operation
            before = self._round
            try:
                test()
                if operation and before == self._round:
                    # A coalesced click owns the display, not a second network round.
                    self._operation += 1
                    self._command = operation
                    self._superseded = False
                    self._status("cancelling" if self.status.get("code") == "cancelling" else "processing",
                                 self.status.get("next_at", ""))
            finally:
                self._dispatch_command = ""
        elif operation:
            self._operation_status(operation, "saved")
        return True
