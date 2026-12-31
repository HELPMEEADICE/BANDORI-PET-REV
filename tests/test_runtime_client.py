"""Exercise real UTF-8 framing, including close and races, without a QApplication."""
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import time

import pytest

from bandori_core.runtime_client import RuntimeClient, RuntimeErrorResponse


def frame(key, **args):
    return "RUNTIME\t" + json.dumps(dict(version=1, id=key, **args))


def test_requests_are_bounded_and_correlated_even_after_late_duplicates():
    output = io.BytesIO()
    events = []
    client = RuntimeClient(output, events.append, event=lambda *args: events.append(args))
    try:
        first, a = client.request("character.list")
        second, b = client.request("config.patch", {"changes": {"language": "简体中文"}})
        client.receive(frame(second, result=True))
        client.receive(frame(first, error={"code": "conflict"}))
        client.receive(frame(first, result=False))
        assert b.result(1) is True
        with pytest.raises(RuntimeErrorResponse, match="conflict"):
            a.result(1)
        client.receive('SCREEN_STATUS\t{}')
        client.receive('RUNTIME\t{"version":1,"event":"configuration.changed","data":{"revision":3}}')
        assert events == ['SCREEN_STATUS\t{}', ("configuration.changed", {"revision": 3})]
    finally:
        client.close()
    messages = [json.loads(line.split(b"\t")[1]) for line in output.getvalue().splitlines()]
    assert [m["id"] for m in messages] == [first, second]
    assert messages[1]["params"]["changes"]["language"] == "简体中文"


def test_timeout_does_not_recursively_resend_cancellation():
    out = io.BytesIO()
    client = RuntimeClient(out, lambda _: None)
    key, pending = client.request("llm.test_connection", timeout=0)
    client.expire()
    with pytest.raises(TimeoutError):
        pending.result(1)
    client.receive(frame(key, result=True))
    client.cancel(key + 1, expired=True)
    client.close()
    assert [json.loads(line.split(b"\t")[1])["method"] for line in out.getvalue().splitlines()] == [
        "llm.test_connection", "runtime.cancel"]


def test_cancel_busy_and_close_complete_once():
    client = RuntimeClient(io.BytesIO(), lambda _: None)
    requests = [client.request("models.list") for _ in range(client.LIMIT)]
    with pytest.raises(RuntimeErrorResponse, match="busy"):
        client.request("models.list")
    client.cancel(requests[0][0])
    client.close()
    client.close()
    assert requests[0][1].cancelled()
    for _, pending in requests[1:]:
        with pytest.raises(ConnectionError):
            pending.result(timeout=1)
    with pytest.raises(ConnectionError):
        client.request("runtime.status")
    assert not client._writer.is_alive()


def test_reader_disconnect_and_fresh_connection_do_not_replay_work():
    for _ in range(2):
        notices = []
        disconnected = threading.Event()
        client = RuntimeClient(io.BytesIO(), notices.append, disconnected=disconnected.set)
        first, answer = client.request("models.list")
        _, pending = client.request("database.usage")
        read, write = os.pipe()
        try:
            client.start(read)
            encoded = (frame(first, result="安静") + "\n").encode()
            os.write(write, encoded[:12])
            os.write(write, encoded[12:])
            assert answer.result(timeout=2) == "安静"
        finally:
            os.close(write)
            os.close(read)
        assert disconnected.wait(timeout=2)
        with pytest.raises(ConnectionError):
            pending.result(timeout=2)
        client.close()


def test_gui_thread_cannot_wait_and_background_cancellation_is_bounded():
    output = io.BytesIO()
    client = RuntimeClient(output, lambda _: None)
    try:
        with pytest.raises(RuntimeError, match="Qt event loop"):
            client.worker_call("llm.list_models", {}, lambda: False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            cancel = threading.Event()
            task = pool.submit(client.worker_call, "llm.list_models", {}, cancel.is_set)
            deadline = time.monotonic() + 2
            while not output.getvalue() and time.monotonic() < deadline:
                time.sleep(0.005)
            cancel.set()
            assert task.result(timeout=1) is None
    finally:
        client.close()
    assert b"runtime.cancel" in output.getvalue()


def test_invalid_reply_or_excess_frame_never_commits():
    client = RuntimeClient(io.BytesIO(), lambda _: None)
    try:
        key, future = client.request("config.patch", {"changes": {"fps": 99}})
        for line in ['RUNTIME\t{}', 'RUNTIME\t{"version":2,"id":1,"result":true}',
                     frame(key, error={}, result={}), frame(key, error="text")]:
            with pytest.raises(ValueError):
                client.receive(line)
        with pytest.raises(ValueError, match="too large"):
            client.request("config.patch", {"payload": "x" * client.MAX_FRAME})
        assert not future.done()
    finally:
        client.close()


def test_window_exit_after_owner_eof_does_not_requeue_commands():
    output = io.BytesIO()
    disconnected = threading.Event()
    client = RuntimeClient(output, lambda _: None, disconnected=disconnected.set)
    read, write = os.pipe()
    try:
        client.start(read)
    finally:
        os.close(read)
        os.close(write)
    assert disconnected.wait(2)
    assert client.send_command("EXIT") is None
    assert client.send_command("SCREEN_SETTINGS_QUERY", "status") is None
    assert not output.getvalue()
    client.close()


def test_local_backpressure_rejects_apply_without_sending_paid_command():
    output = io.BytesIO()
    received = []
    client = RuntimeClient(output, received.append)
    try:
        for _ in range(client.LIMIT):
            client.request("runtime.status")
        body = json.dumps(dict(screen_settings_operation="apply:2", screen_awareness_test_requested=True))
        assert client.send_command("SETTINGS", body) is None
        assert len(received) == 1
        kind, body = received[0].split("\t")
        assert kind == "SCREEN_SETTINGS_ACK"
        assert json.loads(body) == dict(operation="apply:2", accepted=False, reason="save_failed")
    finally:
        client.close()
    assert b"settings.command" not in output.getvalue()
