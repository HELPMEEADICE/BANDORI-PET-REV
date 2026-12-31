import json
import uuid

import pytest

from tests.native_settings import settings_runtime as settings_runtime


def _unique_key(prefix: str) -> str:
    return f"test-{prefix}-{uuid.uuid4().hex}"


def test_adaptive_polling_backs_off_and_immediately_recovers():
    from bandori_core.ipc_bus import AdaptivePollInterval

    state = AdaptivePollInterval(
        active_interval_ms=15,
        idle_interval_ms=90,
        empty_polls_before_idle=3,
    )

    assert [state.observe(False) for _ in range(3)] == [15, 15, 90]
    assert state.observe(False) == 90
    assert state.observe(True) == 15
    assert state.empty_polls == 0


def test_shared_memory_queue_delivers_lines_in_order():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("order")
    writer = SharedMemoryLineQueue.create(key, slot_count=4, slot_size=256)
    reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    try:
        assert writer.publish("ACTION\tkasumi\twave\n")
        assert writer.publish("SETTINGS\t{}")

        assert reader.read_available() == ["ACTION\tkasumi\twave", "SETTINGS\t{}"]
        assert reader.read_available() == []
    finally:
        reader.close()
        writer.close()


def test_shared_memory_queue_readers_have_independent_cursors():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("cursors")
    writer = SharedMemoryLineQueue.create(key, slot_count=4, slot_size=256)
    first_reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    second_reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    try:
        writer.publish("PEER_POS\t{\"x\":1}")

        assert first_reader.read_available() == ["PEER_POS\t{\"x\":1}"]
        assert second_reader.read_available() == ["PEER_POS\t{\"x\":1}"]
    finally:
        second_reader.close()
        first_reader.close()
        writer.close()


def test_peer_position_batches_keep_only_the_latest_update_per_character():
    from bandori_core.shared_memory_ipc import (
        coalesce_latest_peer_positions,
        encode_ipc_envelope,
    )

    kasumi_old = encode_ipc_envelope(
        "pet-kasumi", 'PEER_POS\t{"character":"kasumi","x":1,"y":2}'
    )
    action = encode_ipc_envelope("pet-kasumi", "ACTION\tkasumi\twave")
    ran_old = encode_ipc_envelope(
        "pet-ran", 'PEER_POS\t{"character":"ran","x":3,"y":4}'
    )
    malformed = encode_ipc_envelope("pet-bad", "PEER_POS\tnot-json")
    kasumi_new = encode_ipc_envelope(
        "pet-kasumi", 'PEER_POS\t{"character":"kasumi","x":5,"y":6}'
    )
    ran_new = encode_ipc_envelope(
        "pet-ran", 'PEER_POS\t{"character":"ran","x":7,"y":8}'
    )

    assert coalesce_latest_peer_positions([
        kasumi_old,
        action,
        ran_old,
        malformed,
        kasumi_new,
        ran_new,
    ]) == [action, malformed, kasumi_new, ran_new]


def test_peer_drag_batches_keep_latest_cumulative_offset_per_session():
    from bandori_core.shared_memory_ipc import (
        coalesce_latest_peer_positions,
        encode_ipc_envelope,
    )

    first = encode_ipc_envelope(
        "pet-ran",
        'PEER_DRAG\t{"character":"ran","drag_id":"one","total_dx":5,"total_dy":2}',
    )
    second = encode_ipc_envelope(
        "pet-ran",
        'PEER_DRAG\t{"character":"ran","drag_id":"one","total_dx":80,"total_dy":20}',
    )
    another_session = encode_ipc_envelope(
        "pet-ran",
        'PEER_DRAG\t{"character":"ran","drag_id":"two","total_dx":3,"total_dy":4}',
    )

    assert coalesce_latest_peer_positions([first, second, another_session]) == [
        second,
        another_session,
    ]


def test_shared_memory_queue_overflow_returns_recent_complete_messages():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("overflow")
    writer = SharedMemoryLineQueue.create(key, slot_count=2, slot_size=256)
    reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    try:
        writer.publish("one")
        writer.publish("two")
        writer.publish("three")

        assert reader.read_available() == ["two", "three"]
        assert reader.dropped_messages == 1
    finally:
        reader.close()
        writer.close()


def test_reliable_and_lossy_lanes_keep_reliable_commands_during_lossy_overflow():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    lossy_key = _unique_key("lossy-lane")
    reliable_key = _unique_key("reliable-lane")
    lossy_writer = SharedMemoryLineQueue.create(lossy_key, slot_count=2, slot_size=256)
    reliable_writer = SharedMemoryLineQueue.create(
        reliable_key, slot_count=4, slot_size=256
    )
    lossy_reader = SharedMemoryLineQueue.attach(lossy_key, start_at_tail=False)
    reliable_reader = SharedMemoryLineQueue.attach(reliable_key, start_at_tail=False)
    try:
        for number in range(10):
            assert lossy_writer.publish(f"PEER_POS\t{number}")
        assert reliable_writer.publish("SETTINGS\t{}")
        assert reliable_writer.publish("CHAT_EVENT\t{}")

        assert reliable_reader.read_available() == ["SETTINGS\t{}", "CHAT_EVENT\t{}"]
        assert lossy_reader.read_available() == ["PEER_POS\t8", "PEER_POS\t9"]
        assert lossy_reader.dropped_messages == 8
    finally:
        reliable_reader.close()
        lossy_reader.close()
        reliable_writer.close()
        lossy_writer.close()


def test_default_shared_memory_queue_accepts_large_settings_payloads():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("large")
    writer = SharedMemoryLineQueue.create(key)
    reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    large_line = "SETTINGS\t" + ("x" * 32768)
    try:
        assert writer.publish(large_line)
        assert reader.read_available() == [large_line]
    finally:
        reader.close()
        writer.close()


def test_closed_shared_memory_queue_read_write_are_noops():
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("closed")
    queue = SharedMemoryLineQueue.create(key, slot_count=1, slot_size=128)
    queue.close()

    assert not queue.publish("ACTION\tkasumi\twave")
    assert queue.read_available() == []


def test_default_shared_memory_queue_stays_below_macos_shared_memory_budget():
    from bandori_core.shared_memory_ipc import (
        _DEFAULT_SLOT_COUNT,
        _DEFAULT_SLOT_SIZE,
        _queue_memory_size,
    )

    assert _queue_memory_size(_DEFAULT_SLOT_COUNT, _DEFAULT_SLOT_SIZE) < 4 * 1024 * 1024
    assert _DEFAULT_SLOT_SIZE >= 32768


def test_shared_memory_queue_uses_only_configured_smaller_fallbacks():
    from bandori_core.shared_memory_ipc import _queue_slot_count_candidates

    assert _queue_slot_count_candidates(
        32,
        using_default=False,
        fallback_slot_counts=(16, 8),
    ) == [32, 16, 8]
    assert _queue_slot_count_candidates(
        8,
        using_default=False,
        fallback_slot_counts=(8, 4, 2, 16),
    ) == [8, 4, 2]


def test_main_and_radial_ipc_fit_macos_shared_memory_budget():
    from bandori_core.ipc_bus import (
        MAIN_CONTROL_SLOT_COUNT,
        MAIN_IPC_SLOT_SIZE,
        MAIN_RELIABLE_INBOUND_SLOT_COUNT,
        RADIAL_SLOT_COUNT,
        RADIAL_SLOT_SIZE,
    )
    from bandori_core.shared_memory_ipc import (
        _DEFAULT_SLOT_COUNT,
        _DEFAULT_SLOT_SIZE,
        _queue_memory_size,
    )

    main_ipc_bytes = (
        2 * _queue_memory_size(_DEFAULT_SLOT_COUNT, _DEFAULT_SLOT_SIZE)
        + _queue_memory_size(
            MAIN_RELIABLE_INBOUND_SLOT_COUNT,
            MAIN_IPC_SLOT_SIZE,
        )
        + _queue_memory_size(
            MAIN_CONTROL_SLOT_COUNT,
            MAIN_IPC_SLOT_SIZE,
        )
    )
    radial_ipc_bytes = _queue_memory_size(RADIAL_SLOT_COUNT, RADIAL_SLOT_SIZE)

    assert main_ipc_bytes + radial_ipc_bytes < 4 * 1024 * 1024


@pytest.fixture
def routed(monkeypatch):
    from contextlib import ExitStack, closing
    from bandori_core import ipc_bus as bus
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, decode_ipc_envelope, encode_ipc_envelope

    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", _unique_key("main-router"))
    with ExitStack() as stack:
        router = stack.enter_context(closing(bus.NativeRouter(bus.main_queue_paths(), "owner", [
            "REGISTER", "UNREGISTER", "NATIVE_EVENT", "PEER_OFFLINE",
        ])))
        queues = {}
        assert bus.attach_main_ipc_queues(queues)
        for q in queues.values():
            stack.callback(q.close)

        def send(peer, line):
            reliable = bus.is_reliable_ipc_line(line)
            lane = queues["reliable_inbound" if reliable else "inbound"]
            assert lane.publish(encode_ipc_envelope(peer, line, reliable=reliable))
            router.sync()

        def read(queue):
            return [decode_ipc_envelope(raw) for raw in queues[queue].read_available()]

        yield router, send, read


def test_main_uses_a_separate_control_queue_for_reliable_commands(routed):
    router, send, read = routed
    send("c", "REGISTER\tCHAT\ta")
    send("c", "ACTION\ta\twave")
    send("c", 'NATIVE_CONTROL\t{"character":"a","command":"motion"}')
    assert router.publish("SHUTDOWN")
    frame, = read("broadcast")
    assert frame.line == "ACTION\ta\twave" and not frame.reliable
    first, last = read("control")
    assert first.reliable and first.line.startswith("NATIVE_CONTROL\t")
    assert last.reliable and last.line == "SHUTDOWN"


def test_reliable_classifier_covers_control_and_user_visible_events():
    from bandori_core.ipc_bus import is_reliable_ipc_line

    for line in (
        "REGISTER\tPET\tkasumi",
        "UNREGISTER\tPET\tkasumi",
        "PEER_OFFLINE\t{}",
        "PEER_DRAG_END\t{}",
        'NATIVE_EVENT\t{"event":"context_menu"}',
        "FOCUS_CHAT\tkasumi",
        "SETTINGS\t{}",
        "SCREEN_STATUS\t{}",
        "SCREEN_HISTORY\t{}",
        "CHAT_INTERACTION\t[]",
        "MODEL\tkasumi",
        "CHAT_EVENT\t{}",
        "REMINDER_EVENT\t{}",
        "POKE_USER\tkasumi",
    ):
        assert is_reliable_ipc_line(line)

    assert not is_reliable_ipc_line("PEER_POS\t{}")


def test_new_ipc_peer_gets_only_accepted_settings_never_paid_command(settings_runtime):
    from tests.test_config_save_result import _block_config_replace

    relay = settings_runtime
    command = dict(language="ja", screen_awareness_test_requested=True, screen_settings_operation="one")
    assert relay.submit(command)
    assert relay.test_dispatched
    before = relay.value("fps")
    with _block_config_replace(relay.path):
        assert not relay.submit(dict(command, screen_settings_operation="two", fps=90))
    assert relay.value("fps") == before
    assert relay.status["code"] == "save_failed"
    kind, raw = relay.replay().split("\t", 1)
    assert kind == "SETTINGS" and json.loads(raw) == {"language": "ja"}
    statuses = relay.host.recorded(relay.pid, "stdin", "SCREEN_STATUS\t")
    assert sum(json.loads(msg.partition("\t")[2])["code"] == "processing" for msg in statuses) == 1


@pytest.mark.parametrize("kind", ["CHAT", "SETTINGS"])
def test_pending_registration_after_control_becomes_available(monkeypatch, kind):
    from contextlib import ExitStack, closing
    from bandori_core import ipc_bus as bus
    from tests.chat_peer import ChatPeer
    from bandori_core.settings_bus import SettingsSender
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue, decode_ipc_envelope

    monkeypatch.setenv("BANDORI_PET_IPC_SERVER_NAME", _unique_key("late-control"))
    peer = _unique_key(kind.lower())
    with ExitStack() as stack:
        def create(key):
            return stack.enter_context(closing(SharedMemoryLineQueue.create(key())))
        create(bus.ipc_inbound_queue_key)
        inbound = create(bus.ipc_reliable_inbound_queue_key)
        create(bus.ipc_broadcast_queue_key)
        if kind == "CHAT":
            chat = ChatPeer(peer, "test")
            queues = chat.queues
            def heartbeat():
                chat.attach(heartbeat=True)
            attach = chat.attach
        else:
            queues = {}
            sender = SettingsSender(queues, peer)
            def heartbeat():
                sender.send("REGISTER\tSETTINGS")
            attach = sender.flush
        heartbeat()
        assert inbound.read_available() == []  # No usable control subscription yet.
        # The simulated partial startup releases its queue owners. The same
        # waiting peers must reattach to all four real router rings on retry.
        stack.close()
        router = stack.enter_context(closing(bus.NativeRouter(bus.main_queue_paths(), "main", [])))
        inbound = stack.enter_context(closing(SharedMemoryLineQueue.attach(bus.ipc_reliable_inbound_queue_key())))
        def broadcast(line, **kwargs):
            return router.publish(line, replay=True, **kwargs)
        assert broadcast('SETTINGS\t{"fps":75}')
        assert broadcast("SHUTDOWN")
        assert attach()  # Ordinary poll; do not wait for the next periodic heartbeat.
        for q in queues.values():
            stack.callback(q.close)
        heartbeat()
        frames = [decode_ipc_envelope(raw) for raw in inbound.read_available()]
        assert len(frames) == 2
        router.sync()
        received = [decode_ipc_envelope(raw).line for raw in queues["control"].read_available()]
        assert received == ["SHUTDOWN"] and router.peers()[0][1] == kind
        assert router.stats()["shutdown_replies"] == 1


def test_main_registers_new_ipc_peer_before_touching_heartbeat(routed):
    router, send, _ = routed
    event = 'NATIVE_EVENT\t{"character":"a","event":"ready"}'
    send("p", event)
    assert not router.has_pet() and router.drain() == []
    send("p", "REGISTER\tPET\ta")
    send("p", event)
    send("p", "REGISTER\tPET\ta")
    assert router.drain() == [("p", "REGISTER\tPET\ta"), ("p", event)]
    assert router.peers() == [("p", "PET", "a", False)]


def test_offline_character_detection_ignores_overlapping_pet_processes(routed):
    router, send, read = routed
    for peer, kind, char in (("p1", "PET", "Kasumi"), ("p2", "PET", "Kasumi"), ("p3", "PET", "Ran"),
                             ("p4", "CHAT", "Aya"), ("p5", "SETTINGS", "Ran")):
        send(peer, f"REGISTER\t{kind}\t{char}")
    router.drain()
    for peer in ("p1", "p3", "p4"):
        send(peer, "UNREGISTER\t")
    assert router.has_pet()
    assert [line for _, line in router.drain() if line.startswith("PEER_OFFLINE")] == [
        'PEER_OFFLINE\t{"character":"Ran"}']
    first, last = read("control")
    assert '"instance":"p1"' in first.line and first.exclude_peer_id == "p1"
    assert last.line == 'PEER_OFFLINE\t{"character":"Ran"}'


def test_main_broadcasts_reliable_offline_events_for_unregister_and_timeout(routed):
    import time
    router, send, read = routed
    for peer in ("gone", "timeout"):
        send(peer, f"REGISTER\tPET\t{peer}")
    send("gone", "UNREGISTER\t")
    send("gone", "UNREGISTER\t")
    first, = read("control")
    assert first.reliable and first.line == 'PEER_OFFLINE\t{"character":"gone"}'
    deadline = time.monotonic() + 12
    while router.has_pet() and time.monotonic() < deadline:
        time.sleep(.1)
    last, = read("control")
    assert last.reliable and last.line == 'PEER_OFFLINE\t{"character":"timeout"}'
    assert not router.has_pet()


def test_ipc_envelope_round_trips_sender_and_exclusion():
    from bandori_core.shared_memory_ipc import decode_ipc_envelope, encode_ipc_envelope

    encoded = encode_ipc_envelope(
        "peer-1",
        "SETTINGS\t{\"dark_theme\":true}\n",
        exclude_peer_id="peer-2",
    )

    decoded = decode_ipc_envelope(encoded)

    assert decoded.sender_id == "peer-1"
    assert decoded.exclude_peer_id == "peer-2"
    assert decoded.line == 'SETTINGS\t{"dark_theme":true}'


def test_internal_process_ipc_no_longer_uses_qt_local_sockets():
    from pathlib import Path

    internal_ipc_files = [
        "bandori_core/ipc_bus.py",
        "main.py",
        "settings_process.py",
        "bandori_core/native_chat.py",
        "native/pet_backend/src/ipc.rs",
        "native/pet_backend/crates/bandori-host/src/windows/radial.rs",
        "native/pet_backend/crates/bandori-host/src/children.rs",
        "native/pet_backend/crates/bandori-host/src/api.rs",
    ]

    for file_name in internal_ipc_files:
        source = Path(file_name).read_text(encoding="utf-8")
        assert "QLocalSocket" not in source
        assert "QLocalServer" not in source


def test_main_clears_stale_pet_peers_when_pet_processes_close(routed):
    router, send, read = routed
    router.own_pet("old", "Kasumi", "casual")
    send("old", "REGISTER\tPET\tKasumi")
    router.retire_pet("old", replacing=True)
    send("old", "REGISTER\tPET\tKasumi")
    assert not router.has_pet() and not read("control")
    router.own_pet("new", "Kasumi", "other")
    send("new", "REGISTER\tPET\tKasumi")
    router.retire_pet("new")
    assert read("control")[0].line == 'PEER_OFFLINE\t{"character":"Kasumi"}'


def test_main_retries_ipc_with_fresh_session_name_on_create_failure(tmp_path):
    from tests.native_runtime import running

    session = _unique_key("conflict")
    shared = tmp_path / "shared"
    shared.mkdir()
    with running(tmp_path / "first", session=session, ipc_directory=shared) as first:
        original = first.pet()
        first_args = first.start(original)["args"]
        original_path = first_args[first_args.index("--inbound") + 1]
        with running(tmp_path / "second", session=session, ipc_directory=shared) as second:
            child = second.pet()
            second_args = second.start(child)["args"]
            assert original_path != second_args[second_args.index("--inbound") + 1]
            assert any("retrying IPC with new session" in line for line in second.errors)
            assert first.pet() == original
            assert second.pet() == child
        assert first.pet() == original
    assert not list(shared.rglob("*.shm"))
    assert not list(shared.rglob("*.session"))


def test_stdout_only_replies_queries_and_reconnection_do_not_replay_paid_test(capsys, settings_runtime):
    import json
    import os
    from unittest.mock import Mock
    from bandori_core.settings_bus import SettingsSender, deliver_screen_reply, read_settings_replies
    from bandori_core.shared_memory_ipc import decode_ipc_envelope
    queue = Mock()
    sender = SettingsSender({"reliable_inbound": queue}, "settings", attach=lambda _: False)
    op = uuid.uuid4().hex
    payload = {"screen_settings_operation": op, "screen_awareness_test_requested": True, "fps": 80}
    sender.send("REGISTER\tSETTINGS")
    sender.send("SETTINGS\t" + json.dumps(payload))
    sender.send("SCREEN_SETTINGS_QUERY\t" + op)
    lines = capsys.readouterr().out.splitlines()
    relay = settings_runtime
    assert relay.submit(json.loads(lines[0].partition("\t")[2]))
    assert relay.test_dispatched and relay.value("fps") == 80
    original, = (line for line in relay.replies if line.startswith("SCREEN_SETTINGS_ACK\t"))
    relay.replies.clear()  # Initial return message was lost.
    response = relay.query(lines[1].split("\t")[1])
    assert response == original
    r, w = os.pipe()
    page = Mock()
    try:
        with os.fdopen(w, "wb") as stream:
            stream.write((response + "\n").encode("ascii"))
        read_settings_replies(r, lambda line: deliver_screen_reply(page, line))
    finally:
        os.close(r)
    receipt, = page.accept_screen_receipt.call_args.args
    assert receipt["operation"] == op and receipt["accepted"]
    for command in ["MODEL\ta\tb", "LAUNCH"]:
        sender.send(command)
    assert capsys.readouterr().out.splitlines() == ["MODEL\ta\tb", "LAUNCH"]
    sender.attach = lambda _: True
    assert sender.flush()
    queue.publish.assert_called_once()
    assert decode_ipc_envelope(queue.publish.call_args.args[0]).line == "REGISTER\tSETTINGS"
    assert relay.submit(dict(payload, fps=81))
    assert relay.replies == [original] and relay.value("fps") == 80
    statuses = relay.host.recorded(relay.pid, "stdin", "SCREEN_STATUS\t")
    assert sum(json.loads(msg.partition("\t")[2])["code"] == "processing" for msg in statuses) == 1


def test_create_reclaims_stale_segment_left_by_killed_owner():
    import os
    import subprocess
    import sys

    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("stale")
    # Simulate a force-killed owner: the child creates the queue and exits via
    # os._exit, skipping detach, so the System V segment is left behind with
    # zero attaches (the kernel detaches on death but never removes).
    script = (
        "import os, sys\n"
            "from bandori_core.shared_memory_ipc import SharedMemoryLineQueue\n"
        f"SharedMemoryLineQueue.create({key!r}, slot_count=2, slot_size=256)\n"
        "os._exit(0)\n"
    )
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.getcwd(),
        check=True,
        timeout=30,
    )

    # Without reclamation this raises AlreadyExists; with it the stale
    # segment is destroyed and the queue is recreated with a fresh header.
    writer = SharedMemoryLineQueue.create(key, slot_count=2, slot_size=256)
    reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    try:
        assert writer.publish("RECOVERED")
        assert reader.read_available() == ["RECOVERED"]
    finally:
        reader.close()
        writer.close()


def test_create_does_not_tear_down_live_segment():
    import pytest

    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    key = _unique_key("live")
    writer = SharedMemoryLineQueue.create(key, slot_count=2, slot_size=256)
    reader = SharedMemoryLineQueue.attach(key, start_at_tail=False)
    try:
        with pytest.raises(RuntimeError):
            SharedMemoryLineQueue.create(key, slot_count=2, slot_size=256)

        # The failed create must not have destroyed or reset the live queue.
        assert writer.publish("STILL\tALIVE")
        assert reader.read_available() == ["STILL\tALIVE"]
    finally:
        reader.close()
        writer.close()
