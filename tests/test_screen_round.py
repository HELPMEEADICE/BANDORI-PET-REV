"""Settings, platform safety and transactional history contracts.

The scheduler and guarded model transport are exercised by pet-services.
"""

import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bandori_core.config_manager import ConfigManager
from bandori_core.proactive_care_policy import mark_proactive_care_result, screen_eligible_at
from tests.native_settings import active_settings, settings_runtime as settings_runtime
from bandori_platform import capture_safety as safety


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_legacy_platform_is_not_misclassified_as_verified(monkeypatch, platform):
    monkeypatch.setattr(safety.sys, "platform", platform)
    result = safety.check_capture_safety()
    assert result.allowed and result.state == "legacy_unverified"


@pytest.mark.skipif(os.name != "nt", reason="Win32 WTS ABI")
@pytest.mark.parametrize(
    "session,flags,desktop,expected",
    [
        (0, 1, "Default", "safe"),
        (0, 0, "Default", "unsafe"),
        (4, 1, "Default", "unsafe"),
        (0, -1, "Default", "unknown"),
        (0, 1, "Winlogon", "unsafe"),
        (0, 1, None, "unknown"),
    ],
)
def test_windows_requires_active_unlocked_default_desktop(monkeypatch, session, flags, desktop, expected):
    import ctypes as C
    from ctypes import wintypes as W

    # WTSINFOEXW: Level=1, 8-byte aligned union, then session ID, state and flags.
    payload = C.create_string_buffer(512)
    for offset, value in [(0, 1), (8, 7), (12, session), (16, flags)]:
        C.c_int32.from_buffer(payload, offset).value = value

    def query(server, current, kind, output, size):
        assert server is None and current == 0xFFFFFFFF and kind == 25
        C.cast(output, C.POINTER(C.c_void_p))[0] = C.addressof(payload)
        C.cast(size, C.POINTER(W.DWORD))[0] = len(payload)
        return True

    def getname(handle, kind, buf, size, used):
        assert kind == 2
        buf.value = desktop
        return True

    wts = SimpleNamespace(WTSQuerySessionInformationW=Mock(side_effect=query), WTSFreeMemory=Mock())
    ui = SimpleNamespace(
        OpenInputDesktop=Mock(return_value=3 if desktop else None),
        GetUserObjectInformationW=Mock(side_effect=getname),
        CloseDesktop=Mock(),
    )
    monkeypatch.setattr(C, "windll", SimpleNamespace(wtsapi32=wts, user32=ui))
    assert safety.check_capture_safety().state == expected
    wts.WTSFreeMemory.assert_called_once()
    assert ui.CloseDesktop.call_count == int(session == 0 and flags == 1 and bool(desktop))


def test_exact_midnight_quiet_and_interval_bounds():
    now = datetime(2026, 1, 1, 23, 59, 30)
    policy = {
        "quiet_hours_enabled": True,
        "quiet_start": "23:30",
        "quiet_end": "08:00",
        "global_cooldown_minutes": 1,
    }
    assert screen_eligible_at(policy, now, {}, now) == datetime(2026, 1, 2, 8, 1)
    assert screen_eligible_at(dict(policy, enabled=False), now, {}, now) == now + timedelta(minutes=5)
    assert screen_eligible_at(
        dict(policy, enabled=False, global_cooldown_minutes=999), now, {}, now
    ) == now + timedelta(minutes=120)


def test_failed_windows_probe(monkeypatch):
    monkeypatch.setattr(safety.sys, "platform", "win32")
    monkeypatch.setattr(safety, "_windows", Mock(side_effect=OSError()))
    assert not safety.check_capture_safety().allowed


def test_coding_skip_and_first_interval():
    noon = datetime(2026, 1, 1, 12)
    policy = mark_proactive_care_result({}, kind="screen_awareness", now=noon)
    skipped = mark_proactive_care_result(
        policy, kind="screen_awareness", now=noon + timedelta(minutes=30), skip_reason="cooldown"
    )
    assert skipped["last_care_at"] == policy["last_care_at"] == skipped["last_screen_awareness_at"]
    state = {"state": "coding"}
    assert screen_eligible_at(skipped, noon + timedelta(minutes=30), state, noon) == noon + timedelta(hours=1)
    assert screen_eligible_at({**skipped, "enabled": False}, noon, state, noon) == noon + timedelta(
        minutes=30
    )


def test_screen_reply_rechecks_tail_after_another_writer_commits(tmp_path):
    from contextlib import closing
    from bandori_core.database_manager import DatabaseManager

    path = tmp_path / "receipt.db"
    with closing(DatabaseManager(path)) as db, closing(DatabaseManager(path)) as writer:
        conv = db.create_conversation("a", "fixture", "user")
        tail = db.add_message(conv, "user", "existing tail")
        current = writer.add_message(conv, "user", "new tail")
        assert not db.add_screen_assistant(conv, "a", "user", tail, "withdrawn")
        assert not db.add_screen_assistant(conv, "a", "other", current, "wrong profile")
        assert db.add_screen_assistant(conv, "a", "user", current, "presented")
        assert [m["content"] for m in writer.get_messages(conv)] == ["existing tail", "new tail", "presented"]


def test_settings_failure_replay_and_runtime_field_ownership(settings_runtime):
    from tests.test_config_save_result import _block_config_replace

    relay = settings_runtime
    path = relay.path
    owner = ConfigManager(path)
    ui = ConfigManager(path)
    owner.set("proactive_care_policy", {"last_care_at": "2026-01-01T12:00:00"})
    assert owner.save(care_runtime=True)
    ui.set("proactive_care_policy", {"global_cooldown_minutes": 13, "last_care_at": "stale"})
    assert ui.save()
    assert ui.get("proactive_care_policy")["last_care_at"] == "2026-01-01T12:00:00"
    owner.set("proactive_care_policy", {"last_care_at": "2026-01-01T13:00:00"})
    assert owner.save(care_runtime=True)
    assert owner.get("proactive_care_policy")["global_cooldown_minutes"] == 13
    original = owner.get("fps")
    command = {"fps": 21, "screen_awareness_test_requested": True}
    with _block_config_replace(path):
        assert not relay.submit(dict(command, screen_settings_operation="failure"))
    assert relay.status["code"] == "save_failed"
    assert not relay.test_dispatched and relay.value("fps") == ConfigManager(path).get("fps") == original
    assert relay.submit(dict(command, screen_settings_operation="retry"))
    assert json.loads(relay.latest_settings_line.partition("\t")[2])["fps"] == 21
    assert relay.test_dispatched
    assert relay.value("proactive_care_policy")["last_care_at"] == "2026-01-01T13:00:00"
    assert relay.value("proactive_care_policy")["global_cooldown_minutes"] == 13


def test_owner_accepts_normalized_import_before_first_due_round(tmp_path):
    from tests.test_config_save_result import _block_config_replace

    receiver = dict(llm_api_url="https://new-main.invalid/v1", llm_model_id="new-main",
                    llm_aux_api_url="https://new-aux.invalid/v1", llm_aux_model_id="new-aux")
    initial = dict(receiver, screen_awareness_enabled=True, screen_awareness_model_mode="main",
                   dark_theme=False)
    with active_settings(tmp_path / "receiver", config=initial) as relay:
        path = relay.path
        other = ConfigManager(path)
        other.update(dict(llm_aux_api_url="https://unselected.invalid/v1", llm_aux_model_id="unselected",
                          screen_awareness_enabled=False, dark_theme=True))
        assert other.save()  # An independent writer silently saved B.
        previous = path.read_bytes()
        command = dict(receiver, screen_awareness_enabled=True, screen_awareness_model_mode="  AuX ")
        with _block_config_replace(path):
            assert not relay.submit(dict(command, screen_settings_operation="blocked"))
        events = [(kind, json.loads(raw)) for kind, raw in (line.split("\t", 1) for line in relay.replies)]
        assert [k for k, _ in events] == ["SCREEN_STATUS", "SCREEN_SETTINGS_ACK"]
        assert events[-1][1]["operation"] == "blocked" and not events[-1][1]["accepted"]
        assert path.read_bytes() == previous
        assert relay.value("screen_awareness_model_mode") == "main"
        # A live owner can already have observed the external writer. It must
        # never have applied the uncommitted receiver selection or aux mode.
        before = relay.latest_settings_line
        if before:
            update = json.loads(before.partition("\t")[2])
            if isinstance(update, list):
                # An independent save can remove a legacy config field. This
                # invalidates by name, and must only refer to committed changes.
                assert "screen_awareness_model_mode" not in update
                assert "screen_awareness_enabled" in update
                assert json.loads(previous)["screen_awareness_model_mode"] == "main"
            else:
                assert update.get("screen_awareness_model_mode") != "aux"
        assert relay.submit(dict(command, screen_settings_operation="import"))
        assert relay.replies[0].startswith("SCREEN_SETTINGS_ACK\t")
        ack = json.loads(relay.replies[0].partition("\t")[2])
        assert ack["accepted"] and ack["operation"] == "import"
        data = json.loads(relay.latest_settings_line.partition("\t")[2])
        disk = json.loads(path.read_bytes())
        for key, value in dict(receiver, screen_awareness_enabled=True, screen_awareness_model_mode="aux").items():
            assert data[key] == disk[key] == relay.value(key) == value
        assert relay.value("dark_theme") == disk["dark_theme"] is True and "dark_theme" not in data
        assert not relay.test_dispatched
        assert relay.submit({"screen_awareness_enabled": "true"})
        assert relay.value("screen_awareness_enabled") is False
