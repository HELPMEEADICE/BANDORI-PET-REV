import io
import json
import os
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from bandori_platform.screen_transport import open_screen_request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from bandori_core import screen_round as rounds
from bandori_core.alarm_manager import ReminderScheduler
from bandori_core.config_manager import ConfigManager
from bandori_core.proactive_care_policy import mark_proactive_care_result, screen_eligible_at
from bandori_core.settings_bus import SettingsRelay, commit_settings_patch
from bandori_platform import screen_awareness as vision, capture_safety as safety
from bandori_platform.desktop_state import elapsed_idle_seconds
from bandori_llm.vision_fallback import analyze_images_with_aux_model


@pytest.mark.parametrize(
    "raw,code,text",
    [
        (
            "<thinking>hidden</thinking>```text\n[smile]也可以。可是……不必\n```",
            "generated",
            "也可以。可是……不必",
        ),
        ("a" * 94 + "。", "generated", "a" * 94 + "。"),
        ("中" * 180, "generated", "中" * 180),
        ("Dr. A saw 3.14... no rush", "generated", "Dr. A saw 3.14... no rush"),
        ("a" * 400, "generated", "a" * 400),
        ("a" * 401, "invalid_format", ""),
        ("a\n\n" * 5 + "b", "generated", "a\n" * 5 + "b"),
        ("a\n" * 7, "invalid_format", ""),
        ("[smile]NO_SPEAK", "no_speak", ""),
        ("NO_VISION", "vision_unavailable", ""),
        ("```text\nNO_VISION\n```", "vision_unavailable", ""),
        ("<think>h</think>", "empty_output", ""),
    ],
)
def test_output(raw, code, text):
    assert rounds.screen_text(raw) == (code, text)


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


def test_failed_windows_probe_and_tick_wrap(monkeypatch):
    monkeypatch.setattr(safety.sys, "platform", "win32")
    monkeypatch.setattr(safety, "_windows", Mock(side_effect=OSError()))
    assert not safety.check_capture_safety().allowed
    assert elapsed_idle_seconds(2**32 + 750, 2**32 - 250) == 1
    assert elapsed_idle_seconds(2**32 + 3000, 1000) == 2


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


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    from bandori_core import alarm_manager as alarms

    cfg = ConfigManager(tmp_path / "config.json")
    cfg.update(
        dict(
            screen_awareness_enabled=True,
            screen_awareness_character="a",
            screen_awareness_character_mode="fixed",
            llm_api_key="key",
            llm_model_id="main",
            llm_api_url="https://main.invalid/v1",
            llm_aux_api_url="https://aux.invalid/v1",
            llm_aux_model_id="aux",
            llm_aux_api_key="aux-key",
        )
    )
    db = Mock()
    db.get_last_conversation.return_value = {"id": 19}
    monkeypatch.setattr(alarms, "DatabaseManager", lambda: db)
    monkeypatch.setattr(alarms, "TTSPlayer", Mock(return_value=Mock(is_idle=Mock(return_value=True))))
    monkeypatch.setattr(rounds, "build_system_prompt", lambda *args: "persona")
    monkeypatch.setattr(rounds, "build_relationship_context", lambda *args: "relationship")
    services = Mock()
    services.screen_instance.return_value = "instance"
    services.screen_character.return_value = "a"
    services.screen_busy.return_value = False
    services.present_screen.return_value = "presented"
    statuses = []
    net = []
    grabs = []
    control = SimpleNamespace(
        safety="safe", answer="[smile]A thought... perhaps later", aux_answer="summary",
        after=None, fail="", capture_ok=True
    )

    def probe():
        return safety.Safety(control.safety, "test")

    monkeypatch.setattr(vision, "check_capture_safety", probe)
    monkeypatch.setattr(rounds, "check_capture_safety", probe)
    monkeypatch.setattr(vision, "current_desktop_state", lambda: {"state": "unknown"})

    def grab(width, before_grab):
        before_grab()
        grabs.append(width)
        if not control.capture_ok:
            raise OSError()
        return "data:image/png;base64,tiny", 1, 1, 1, 1

    monkeypatch.setattr(vision, "capture_screenshot_data_url", grab)

    def transport(worker, request, timeout):
        worker._before_write(model_request=True)
        assert timeout <= 50
        body = json.loads(request.data)
        model = body["model"]
        net.append((model, request.full_url, body))
        if control.after:
            control.after(model)
        if model == control.fail:
            raise OSError()
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": control.aux_answer if model == "aux" else control.answer}}]}
            ).encode()
        )

    monkeypatch.setattr(vision, "open_screen_request", transport)
    notify = Mock(return_value=True)
    clock = [datetime(2026, 1, 1, 12)]
    monkeypatch.setattr(rounds, "local_now", lambda: clock[0])
    monkeypatch.setattr(vision, "local_now", lambda: clock[0])
    s = ReminderScheduler(
        cfg,
        Mock(),
        Mock(),
        notify,
        services=services,
        notification_available=lambda: True,
        chat_busy=lambda: False,
        publish_status=statuses.append,
    )
    s._current_desktop_state = lambda: {"state": "unknown"}
    s._timer.stop()
    s._speak_tts_text = Mock()

    def complete():
        if s._screen:
            loop = QEventLoop()
            worker = s._screen_awareness_worker
            worker.finished.connect(loop.quit)
            QTimer.singleShot(1500, loop, loop.quit)
            loop.exec()
            app.processEvents()
        assert s._screen is None
        return s.screen_status["code"]

    yield s, cfg, control, services, notify, grabs, net, clock, complete
    s.stop()
    app.processEvents()


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("disabled", "disabled"),
        ("busy", "busy"),
        ("locked", "safety_unsafe"),
        ("unknown", "safety_unknown"),
        ("quiet", "quiet_hours"),
        ("scene", "scene"),
        ("blocked", "scene"),
        ("config", "config"),
        ("target", "target"),
    ],
)
def test_preflight_never_captures(pipeline, reason, expected):
    s, cfg, control, svc, _, grabs, net, _, _ = pipeline
    if reason == "disabled":
        cfg.set("screen_awareness_enabled", False)
    elif reason == "busy":
        svc.screen_busy.return_value = True
    elif reason in ("locked", "unknown"):
        control.safety = "unsafe" if reason == "locked" else "unknown"
    elif reason == "quiet":
        cfg.set(
            "proactive_care_policy", dict(quiet_hours_enabled=True, quiet_start="00:00", quiet_end="23:59")
        )
    elif reason in ("scene", "blocked"):
        cfg.set(
            "proactive_care_policy",
            {
                "state_rules": {
                    "unknown": {"mode": "silent"} if reason == "scene" else {"allow_screen_awareness": False}
                }
            },
        )
    elif reason == "config":
        cfg.set("llm_api_key", "")
    elif reason == "target":
        svc.screen_instance.return_value = None
    assert not s.trigger_screen_awareness_now()
    assert s.screen_status["code"] == expected and not grabs and not net and s.last_attempt_at is None


@pytest.mark.parametrize(
    "mode,fail,answer,expected",
    [
        ("main", "", "NO_SPEAK", "no_speak"),
        ("main", "", "NO_VISION", "vision_unavailable"),
        ("aux", "", "NO_VISION", "vision_unavailable"),
        ("aux", "aux", "text", "aux_failed"),
        ("main", "main", "text", "main_failed"),
        ("main", "", "x" * 401, "invalid_format"),
        ("main", "", "", "empty_output"),
        ("main", "", "hello", "presented"),
        ("aux", "", "hello", "presented"),
    ],
)
def test_single_paid_round(pipeline, mode, fail, answer, expected):
    s, cfg, c, svc, _, _, net, clock, complete = pipeline
    cfg.set("screen_awareness_model_mode", mode)
    c.fail = fail
    c.answer = answer
    assert s.trigger_screen_awareness_now() and not s.trigger_screen_awareness_now()
    assert complete() == expected
    assert s.last_attempt_at == clock[0]
    assert [v[0] for v in net] == (["main"] if mode == "main" else ["aux"] if fail else ["aux", "main"])
    if mode == "aux" and not fail:
        assert "data:image" not in str(net[-1]) and "summary" in str(net[-1])
        assert "data:image" in str(net[0]) and "aux.invalid" in net[0][1]
    assert bool(cfg.get("proactive_care_policy")["last_care_at"]) == (expected == "presented")
    assert svc.present_screen.call_count == s._speak_tts_text.call_count == int(expected == "presented")
    s._maybe_trigger_screen_awareness(clock[0])
    assert s._screen is None


def test_no_capture_cost_reload_resume_and_automatic_due(pipeline):
    s, cfg, c, svc, _, grabs, net, clock, complete = pipeline
    first = s._next_screen_awareness_at
    cfg.set("dark_theme", True)
    s.reload()
    assert s._next_screen_awareness_at == first
    s._maybe_trigger_screen_awareness(clock[0])
    assert not grabs
    c.capture_ok = False
    assert s.trigger_screen_awareness_now()
    assert complete() == "capture_failed"
    assert s.last_attempt_at is None and not net and not cfg.get("proactive_care_policy")["last_care_at"]
    c.capture_ok = True
    clock[0] = first + timedelta(hours=8)
    s.screen_resumed()
    s._maybe_trigger_screen_awareness(clock[0])
    assert not net
    clock[0] += timedelta(minutes=1)
    s._maybe_trigger_screen_awareness(clock[0])
    assert complete() == "presented"
    s._maybe_trigger_screen_awareness(clock[0])
    assert len(net) == 1 and s._screen is None


@pytest.mark.parametrize("late", ["instance", "user", "disabled", "safety", "busy", "recipient"])
def test_late_changes_no_presentation(pipeline, late):
    s, cfg, c, svc, _, _, net, _, complete = pipeline

    def change(model):
        if late == "instance":
            svc.screen_instance.return_value = "new"
        elif late == "user":
            cfg.set("pov_mode", "role")
            cfg.set("pov_role_character", "other")
        elif late == "busy":
            svc.screen_busy.return_value = True
        elif late == "safety":
            c.safety = "unsafe"
        elif late == "recipient":
            cfg.set("llm_api_url", "https://changed.invalid")
        else:
            cfg.set("screen_awareness_enabled", False)

    c.after = change
    assert s.trigger_screen_awareness_now()
    assert complete() not in ("presented", "history_failed")
    assert len(net) == 1
    svc.present_screen.assert_not_called()
    s._speak_tts_text.assert_not_called()


def test_cancel_blocks_until_thread_finished(pipeline):
    s, cfg, _, svc, _, _, net, _, complete = pipeline
    assert s.trigger_screen_awareness_now()
    cfg.set("screen_awareness_enabled", False)
    s.reload()
    assert not s.trigger_screen_awareness_now() and s.screen_status["code"] == "cancelling"
    assert complete() == "disabled" and not net
    svc.present_screen.assert_not_called()

@pytest.mark.parametrize("receipt", ["presented", "history_failed", "changed", "timeout", "cancelled", "error"])
def test_native_bubble_waits_for_display_receipt_before_speech(pipeline, receipt):
    scheduler, _, _, services, _, _, _, _, _ = pipeline
    future = Future()
    services.present_screen.return_value = future
    assert scheduler.trigger_screen_awareness_now()
    loop = QEventLoop()
    scheduler._screen_awareness_worker.finished.connect(loop.quit)
    QTimer.singleShot(1500, loop, loop.quit)
    loop.exec()
    QApplication.processEvents()
    assert scheduler._screen["receipt"] is future
    assert scheduler.screen_status["code"] == "presenting"
    assert not scheduler._speak_tts_text.called
    if receipt == "cancelled":
        scheduler._cancel_screen("cancelled")
        assert future.cancelled()
    elif receipt == "error":
        future.set_exception(RuntimeError())
    else:
        future.set_result(receipt)
    assert scheduler._screen is None
    assert scheduler.screen_status["code"] == ("presentation_failed" if receipt == "error" else receipt)
    accepted = receipt in ("presented", "history_failed")
    assert bool(next(iter(scheduler._recent.values()))) == accepted
    assert scheduler._speak_tts_text.called == accepted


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


@pytest.mark.parametrize("receipt", ["changed", "history_failed"])
def test_compact_receipt_controls_success_dedupe_and_speech(pipeline, receipt):
    from bandori_core.native_chat import Child, CompactProxy
    from bandori_ui.native_pet_services import NativePetServices

    scheduler, cfg, control, services, _, _, _, _, complete = pipeline
    child = Child(None, compact=True)
    child.runtime = SimpleNamespace(services=services)
    proxy = CompactProxy(child, "a")
    services._overlays = {"a": proxy}
    services._ensure_overlay.return_value = proxy
    services.present_screen.side_effect = lambda ctx, text: NativePetServices.present_screen(services, ctx, text)
    control.answer = "fixture sentence"
    responses = iter((receipt, "presented"))
    requests = []

    def deliver(**frame):
        if frame["command"] == "present":
            request = frame["data"]
            requests.append(request)
            reply = {"request": request["request"], "conv_id": request["conv_id"], "code": next(responses)}
            QTimer.singleShot(0, child, lambda: proxy.receive("receipt", reply))
        return True

    child.post = deliver
    assert scheduler.trigger_screen_awareness_now() and complete() == receipt
    assert requests[0]["text"] == control.answer and requests[0]["conv_id"] == 19
    visible = receipt == "history_failed"
    policy = cfg.get("proactive_care_policy")
    assert bool(policy["last_care_at"]) == bool(policy["last_screen_awareness_at"]) == visible
    assert scheduler._speak_tts_text.call_count == int(visible)
    services.broadcast.assert_not_called()

    # The same sentence is suppressed only if it was actually presented.
    assert scheduler.trigger_screen_awareness_now() and complete() == ("duplicate" if visible else "presented")
    scheduler._speak_tts_text.assert_called_once_with(control.answer, "a")
    if visible:
        assert len(requests) == 1
        services.broadcast.assert_not_called()
    else:
        assert len(requests) == 2 and requests[0]["request"] != requests[1]["request"]
        services.broadcast.assert_called_once()
        kind, raw = services.broadcast.call_args.args[0].split("\t", 1)
        assert kind == "SCREEN_HISTORY"
        assert json.loads(raw) == {"character": "a", "user_key": requests[1]["user_key"], "conv_id": 19}


def test_duplicate_and_notification_receipts(pipeline):
    s, cfg, c, svc, notify, _, _, _, complete = pipeline
    assert s.trigger_screen_awareness_now() and complete() == "presented"
    c.answer = "A thought, perhaps later!"
    assert s.trigger_screen_awareness_now() and complete() == "duplicate"
    cfg.set("screen_awareness_display_mode", "system")
    assert s.trigger_screen_awareness_now() and complete() == "duplicate"
    c.answer = "Different"
    notify.return_value = False
    assert s.trigger_screen_awareness_now() and complete() == "notification_unavailable"
    notify.return_value = True
    assert s.trigger_screen_awareness_now() and complete() == "notification_submitted"
    assert svc.present_screen.call_count == 1 and s._speak_tts_text.call_count == 2
    for answer in ("Different", "different!"):
        c.answer = answer
        assert s.trigger_screen_awareness_now() and complete() == "duplicate"
    assert notify.call_count == 2
    cfg.set("screen_awareness_display_mode", "floating")
    assert s.trigger_screen_awareness_now() and complete() == "duplicate"
    assert svc.present_screen.call_count == 1 and s._speak_tts_text.call_count == 2
    cfg.set("screen_awareness_display_mode", "system")
    cfg.set("pov_mode", "role")
    cfg.set("pov_role_character", "another-user")
    assert s.trigger_screen_awareness_now() and complete() == "notification_submitted"
    svc.screen_character.return_value = "another-character"
    cfg.set("screen_awareness_character", "another-character")
    assert s.trigger_screen_awareness_now() and complete() == "notification_submitted"
    assert notify.call_count == 4


def test_same_tick_dispatch_respects_timeout_cap(pipeline, monkeypatch):
    s, _, _, _, _, _, _, _, complete = pipeline
    # Crossing 512 seconds rounds (start + 50) - start to 50.00000000000006.
    fake = SimpleNamespace(monotonic=lambda: 462.016)
    monkeypatch.setattr(rounds, "time", fake)
    monkeypatch.setattr(vision, "time", fake)
    assert s.trigger_screen_awareness_now() and complete() == "presented"


def test_budget_checked_at_dispatch_and_after_slow_aux(pipeline, monkeypatch):
    s, cfg, c, _, _, _, net, _, complete = pipeline
    ticks = [10.0]
    fake = SimpleNamespace(monotonic=lambda: ticks[0])
    monkeypatch.setattr(rounds, "time", fake)
    monkeypatch.setattr(vision, "time", fake)
    cfg.set("screen_awareness_model_mode", "aux")
    c.after = lambda _: ticks.__setitem__(0, 56.0)
    assert s.trigger_screen_awareness_now() and complete() == "timeout"
    assert [v[0] for v in net] == ["aux"]
    assert s.trigger_screen_awareness_now()
    ticks[0] += 50
    assert complete() == "timeout" and len(net) == 1
    import inspect

    assert inspect.signature(analyze_images_with_aux_model).parameters["timeout"].default == 120


def test_settings_failure_replay_and_runtime_field_ownership(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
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
    calls = []
    lines = []
    relay = SettingsRelay(lambda line, **kwargs: lines.append(line))
    apply = lambda patch: commit_settings_patch(owner, patch)
    with monkeypatch.context() as p:
        p.setattr(owner, "save", lambda **_: False)
        assert not relay.accept(
            {"fps": 21, "screen_awareness_test_requested": True}, apply, lambda: calls.append(1)
        )
    assert [json.loads(line.partition("\t")[2])["code"] for line in lines] == ["save_failed"]
    assert not calls and owner.get("fps") == original
    assert relay.accept(
        {"fps": 21, "screen_awareness_test_requested": True}, apply, lambda: calls.append(1)
    )
    assert json.loads(lines[-1].partition("\t")[2]) == {"fps": 21} and calls == [1]


@pytest.mark.parametrize(
    "mode,name,key,expected",
    [
        ("off", "Yuki", "anon", "Yuki"),
        ("off", "Jane", "profile-123", "Jane"),
        ("role", "Jane", "profile-123", "Moca"),
        ("off", "", "profile-123", "当前用户"),
    ],
)
def test_relationship_addressee(monkeypatch, mode, name, key, expected):
    monkeypatch.setattr("bandori_llm.llm_manager._build_key_to_name_mapping", lambda: {"moca": "Moca"})
    monkeypatch.setattr(rounds, "tr", lambda k, d: d)
    assert (
        rounds.user_label(
            dict(user_name=name, active_user_profile=key, pov_mode=mode, pov_role_character="moca")
        )
        == expected
    )


def test_aux_stop_before_second_dispatch_and_attempt_visible_in_flight(pipeline):
    s, cfg, c, svc, _, _, net, clock, complete = pipeline
    cfg.set("screen_awareness_model_mode", "aux")
    attempts = []

    def after_aux(model):
        attempts.append(s.last_attempt_at)
        c.safety = "unknown"

    c.after = after_aux
    assert s.trigger_screen_awareness_now() and complete() == "safety_unknown"
    assert [row[0] for row in net] == ["aux"] and attempts == [clock[0]] and not svc.present_screen.called


def test_pre_dispatch_revocation_after_capture(pipeline, monkeypatch):
    s, cfg, _, svc, _, grabs, net, _, complete = pipeline
    grab = vision.capture_screenshot_data_url

    def revoke(*args, **kwargs):
        data = grab(*args, **kwargs)
        cfg.set("screen_awareness_enabled", False)
        return data

    monkeypatch.setattr(vision, "capture_screenshot_data_url", revoke)
    assert s.trigger_screen_awareness_now() and complete() == "disabled"
    assert grabs and not net and s.last_attempt_at is None and not svc.present_screen.called


def test_shortened_interval_and_reenable_use_paid_dispatch_time(pipeline, monkeypatch):
    s, cfg, c, _, _, _, _, clock, complete = pipeline
    mono = [100.]
    for module in (rounds, vision):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: mono[0]))
    c.answer = "NO_SPEAK"
    assert s.trigger_screen_awareness_now() and complete() == "no_speak"
    at = s.last_attempt_at
    clock[0] += timedelta(minutes=10)
    mono[0] += 600
    cfg.set("screen_awareness_enabled", False)
    s.reload()
    cfg.set("screen_awareness_enabled", True)
    cfg.set("proactive_care_policy", {"global_cooldown_minutes": 20})
    s.reload()
    assert s._next_screen_awareness_at == at + timedelta(minutes=20)


def test_scene_relaxes_at_base_tick_without_advancing_paid_clock_on_wall_jump(pipeline, monkeypatch):
    s, _, _, _, _, _, net, clock, complete = pipeline
    mono = [100.]
    for module in (rounds, vision):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: mono[0]))
    scene = ["coding"]
    s._current_desktop_state = lambda: {"state": scene[0]}
    assert s.trigger_screen_awareness_now() and complete() == "presented"
    assert s._next_screen_awareness_at == clock[0] + timedelta(minutes=60)
    clock[0] += timedelta(hours=2)
    scene[0] = "desktop"
    s._maybe_trigger_screen_awareness(clock[0])
    assert len(net) == 1 and s._screen is None
    clock[0] -= timedelta(minutes=90)
    mono[0] += 1800
    s._maybe_trigger_screen_awareness(clock[0])
    assert complete() == "duplicate" and len(net) == 2


def test_revocation_during_platform_probe_prevents_grab(pipeline, monkeypatch):
    s, cfg, _, _, _, grabs, net, _, complete = pipeline
    def probe():
        cfg.set("screen_awareness_enabled", False)
        return safety.Safety("safe", "")
    monkeypatch.setattr(vision, "check_capture_safety", probe)
    assert s.trigger_screen_awareness_now() and complete() == "disabled"
    assert not grabs and not net and not s.last_attempt_at


def _secure_loopback(server, tmp_path, monkeypatch):
    import ipaddress
    import ssl
    from datetime import timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "loopback")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).serial_number(x509.random_serial_number())
            .public_key(key.public_key()).not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem, private = tmp_path / "local.pem", tmp_path / "local.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, private)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)


@pytest.mark.parametrize("phase", ["body", "headers", "tls", "https_body", "https_headers"])
@pytest.mark.parametrize("cancel", [True, False])
def test_slow_transport_releases_worker_off_gui_before_server_finishes(pipeline, monkeypatch, tmp_path, cancel, phase):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    s, cfg, _, svc, _, _, _, _, _ = pipeline
    started, stop, exhausted = threading.Event(), threading.Event(), threading.Event()
    class Slow(BaseHTTPRequestHandler):
        def handle(self):
            if phase != "tls":
                return super().handle()
            if self.rfile.read(1) == b"\x16":  # TLS ClientHello; no model request written.
                started.set()
                if not stop.wait(2.5):
                    exhausted.set()
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if phase.endswith("headers"):
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            else:
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
            for _ in range(100):
                if stop.wait(.025):
                    return
                try:
                    self.wfile.write(b" ")
                except OSError:
                    return
                started.set()
            exhausted.set()
        def log_message(self, *_):
            pass
    with ThreadingHTTPServer(("127.0.0.1", 0), Slow) as http:
        if phase.startswith("https_"):
            _secure_loopback(http, tmp_path, monkeypatch)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            scheme = "https" if phase == "tls" or phase.startswith("https_") else "http"
            cfg.set("llm_api_url", f"{scheme}://127.0.0.1:{http.server_port}/v1")
            assert s.trigger_screen_awareness_now()
            worker = s._screen_awareness_worker
            worker.deadline = time.monotonic() + (5 if cancel else .6)
            observed = []
            loop = QEventLoop()
            timer = QTimer()
            def check():
                if cancel and started.is_set() and not observed:
                    s._cancel_screen("cancelled")
                    observed.append((exhausted.is_set(), s.trigger_screen_awareness_now()))
            timer.timeout.connect(check)
            timer.start(10)
            worker.finished.connect(loop.quit)
            QTimer.singleShot(3500, loop, loop.quit)
            loop.exec()
            timer.stop()
            QApplication.processEvents()
            assert started.is_set() and not exhausted.is_set() and s._screen is None
            assert bool(s.last_attempt_at) == (phase != "tls") and not svc.present_screen.called
            assert s.screen_status["code"] == ("cancelled" if cancel else "timeout")
            assert observed == ([(False, False)] if cancel else [])
        finally:
            stop.set()
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("stop_reason", ["timeout", "cancelled", "disabled"])
def test_late_dns_cannot_connect_or_write_and_retains_slot(pipeline, monkeypatch, stop_reason):
    import socket
    import threading
    import time
    s, cfg, _, svc, _, _, _, _, complete = pipeline
    entered, release = threading.Event(), threading.Event()
    resolve = socket.getaddrinfo
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return resolve(*args, **kwargs)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        cfg.set("llm_api_url", f"http://127.0.0.1:{listener.getsockname()[1]}/v1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setattr(socket, "getaddrinfo", delayed)
        monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
        assert s.trigger_screen_awareness_now()
        worker = s._screen_awareness_worker
        tick = QTimer()
        observed = []
        def revoke():
            if not entered.is_set() or observed:
                return
            if stop_reason == "timeout":
                worker.deadline = time.monotonic() + .03
            elif stop_reason == "cancelled":
                s._cancel_screen("cancelled")
            else:
                cfg.set("screen_awareness_enabled", False)  # No cancellation signal.
            observed.append(s.trigger_screen_awareness_now())
            QTimer.singleShot(70, tick, release.set)
        tick.timeout.connect(revoke)
        tick.start(5)
        try:
            assert complete() == stop_reason and observed == [False]
            listener.settimeout(.03)
            with pytest.raises(socket.timeout):
                listener.accept()
            assert s.last_attempt_at is None and not svc.present_screen.called
        finally:
            tick.stop()
            release.set()


@pytest.mark.parametrize("late", ["unsafe", "unknown"])
@pytest.mark.parametrize("stage", ["capture", "main"])
def test_lock_during_last_gui_approval_blocks_side_effect(pipeline, monkeypatch, late, stage):
    s, _, ctrl, _, _, grabs, net, _, complete = pipeline
    original = s._approve_screen_stage
    approvals = []
    def approve(worker, requested):
        if requested == stage:
            approvals.append(requested)
            if len(approvals) == 2:
                ctrl.safety = late
        original(worker, requested)
    monkeypatch.setattr(s, "_approve_screen_stage", approve)
    assert s.trigger_screen_awareness_now() and complete() == "safety_" + late
    assert len(approvals) == 2 and bool(grabs) == (stage == "main") and not net and not s.last_attempt_at


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_configured_proxy_routes_post_or_connect_without_direct_dns(pipeline, monkeypatch, scheme):
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    s, cfg, _, _, _, _, _, _, complete = pipeline
    seen = []
    class Proxy(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.command, self.path, body["model"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"NO_SPEAK"}}]}')
        def do_CONNECT(self):
            seen.append((self.command, self.path))
            self.send_error(403)
        def log_message(self, *_):
            pass
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        monkeypatch.setenv(scheme + "_proxy", f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv("no_proxy", "localhost")
        monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
        resolve = socket.getaddrinfo
        def local_only(host, *args):
            assert host == "127.0.0.1"
            return resolve(host, *args)
        monkeypatch.setattr(socket, "getaddrinfo", local_only)
        thread = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            cfg.set("llm_api_url", scheme + "://model.invalid/v1")
            assert s.trigger_screen_awareness_now()
            if scheme == "http":
                assert complete() == "no_speak"
                assert seen == [("POST", "http://model.invalid/v1/chat/completions", "main")]
            else:
                assert complete() == "main_failed" and seen == [("CONNECT", "model.invalid:443")]
                assert s.last_attempt_at is None
        finally:
            proxy.shutdown()
            thread.join()


@contextmanager
def _loopback(handler, secure=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        if secure:
            _secure_loopback(server, *secure)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class _QuietHTTP(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def no_speak(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"choices":[{"message":{"content":"NO_SPEAK"}}]}')


@pytest.mark.parametrize("route,expected", [
    ("same", "no_speak"), ("port", "main_failed"), ("scheme", "main_failed"), ("host", "main_failed"),
    ("ftp", "main_failed"), ("initial_ftp", "main_failed"), ("disabled", "disabled"),
    ("cancelled", "cancelled"), ("timeout", "timeout"),
])
def test_redirect_stays_within_authorized_origin_and_budget(pipeline, monkeypatch, tmp_path, route, expected):
    s, cfg, _, _, _, _, _, _, complete = pipeline
    requests, outside = [], []
    class Other(_QuietHTTP):
        def handle(self):
            outside.append(self.client_address)
            self.wfile.write(b"500 Unexpected connection\r\n")  # Also unblock an unexpected FTP connection.
    class Model(_QuietHTTP):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(("POST", self.headers.get("Authorization")))
            if route == "disabled":
                cfg.set("screen_awareness_enabled", False)
            elif route == "cancelled":
                s._screen_awareness_worker.cancel()
            elif route == "timeout":
                s._screen_awareness_worker.deadline = 0
            location = {
                "port": f"http://127.0.0.1:{other.server_port}/done",
                "host": f"http://localhost:{self.server.server_port}/done",
                "scheme": f"http://127.0.0.1:{self.server.server_port}/done",
                "ftp": f"ftp://127.0.0.1:{other.server_port}/done",
            }.get(route, "/done")
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()
        def do_GET(self):
            requests.append(("GET", self.headers.get("Authorization")))
            self.no_speak()

    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
    secure = route == "scheme"
    with _loopback(Other) as other, _loopback(Model, (tmp_path, monkeypatch) if secure else None) as model:
        url = (f"ftp://127.0.0.1:{other.server_port}" if route == "initial_ftp"
               else f"{'https' if secure else 'http'}://127.0.0.1:{model.server_port}")
        cfg.set("llm_api_url", url + "/v1")
        assert s.trigger_screen_awareness_now() and complete() == expected
    assert not outside
    first = [] if route == "initial_ftp" else [("POST", "Bearer key")]
    assert requests == first + ([("GET", "Bearer key")] if route == "same" else [])
    assert bool(s.last_attempt_at) == bool(first)


def test_verified_https_response_through_local_connect_proxy(pipeline, monkeypatch, tmp_path):
    import select
    import socket
    import urllib.request
    s, cfg, _, _, _, _, _, _, complete = pipeline
    seen = []
    class Model(_QuietHTTP):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.command, self.headers["Authorization"], body["model"]))
            self.no_speak()
    class Proxy(_QuietHTTP):
        def do_CONNECT(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            if self.path != f"127.0.0.1:{model.server_port}":
                self.send_error(403)
                return
            with socket.create_connection(model.server_address, timeout=2) as upstream:
                self.send_response(200, "Connection established")
                self.end_headers()
                streams = [upstream, self.connection]
                while ready := select.select(streams, [], [], 2)[0]:
                    for src in ready:
                        data = src.recv(65536)
                        if not data:
                            return
                        (self.connection if src is upstream else upstream).sendall(data)
    with _loopback(Model, (tmp_path, monkeypatch)) as model, _loopback(Proxy) as proxy:
        monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _: False)
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{proxy.server_port}")
        cfg.set("llm_api_url", f"https://127.0.0.1:{model.server_port}/v1")
        assert s.trigger_screen_awareness_now() and complete() == "no_speak"
        assert seen == [("CONNECT", f"127.0.0.1:{model.server_port}", None), ("POST", "Bearer key", "main")]
        assert s.last_attempt_at


def test_owner_accepts_normalized_import_before_first_due_round(pipeline, tmp_path):
    from tests.test_config_save_result import _block_config_replace
    s, cfg, _, _, _, _, net, clock, complete = pipeline
    clock[0] = s._next_screen_awareness_at
    receiver = dict(llm_api_url="https://new-main.invalid/v1", llm_model_id="new-main",
                    llm_aux_api_url="https://new-aux.invalid/v1", llm_aux_model_id="new-aux")
    path = tmp_path / "config.json"
    cfg.update(receiver)
    assert cfg.save()  # Owner loaded A.
    previous_theme = cfg.get("dark_theme")
    other = ConfigManager(path)
    other.update(dict(llm_aux_api_url="https://unselected.invalid/v1", llm_aux_model_id="unselected",
                      screen_awareness_enabled=False, dark_theme=True))
    assert other.save()  # An independent writer silently saved B.
    previous = path.read_bytes()
    events = []
    def broadcast(line, **_):
        kind, _, raw = line.partition("\t")
        events.append((kind, json.loads(raw)))
        if line.startswith("SETTINGS\t") and not net:
            data = json.loads(line.split("\t", 1)[1])
            assert data["screen_awareness_model_mode"] == "aux"
            assert all(cfg.get(k) == data[k] == v for k, v in receiver.items())
            disk = json.loads(path.read_bytes())
            assert all(disk[k] == v for k, v in receiver.items())
            assert cfg.get("dark_theme") == disk["dark_theme"] is True and "dark_theme" not in data
            assert cfg.get("screen_awareness_enabled") == data["screen_awareness_enabled"] == disk["screen_awareness_enabled"] is True
            s._maybe_trigger_screen_awareness(clock[0])  # Before the first receipt; no page reload.
    relay = SettingsRelay(broadcast)
    command = dict(receiver, screen_awareness_enabled=True, screen_awareness_model_mode="  AuX ")
    apply = lambda p: commit_settings_patch(cfg, p)
    with _block_config_replace(path):
        assert not relay.accept(dict(command, screen_settings_operation="blocked"), apply, None)
    assert [k for k, _ in events] == ["SCREEN_STATUS", "SCREEN_SETTINGS_ACK"]
    assert events[-1][1]["operation"] == "blocked" and not events[-1][1]["accepted"]
    assert not relay.latest_settings_line and path.read_bytes() == previous and not net
    assert cfg.get("screen_awareness_model_mode") == "main" and cfg.get("dark_theme") == previous_theme
    assert cfg.get("llm_aux_api_url") == receiver["llm_aux_api_url"]
    events.clear()
    assert relay.accept(dict(command, screen_settings_operation="import"), apply, None)
    assert [k for k, _ in events[:2]] == ["SETTINGS", "SCREEN_SETTINGS_ACK"]
    assert events[1][1]["accepted"] and events[1][1]["operation"] == "import"
    assert complete() == "presented"
    assert [(model, url, "data:image" in str(body)) for model, url, body in net] == [
        ("new-aux", receiver["llm_aux_api_url"] + "/chat/completions", True),
        ("new-main", receiver["llm_api_url"] + "/chat/completions", False),
    ]
    assert relay.accept({"screen_awareness_enabled": "true"}, lambda p: commit_settings_patch(cfg, p), None)
    assert cfg.get("screen_awareness_enabled") is False


@pytest.mark.parametrize("answer", ["NO_VISION", "```text\nNO_VISION\n```"])
def test_unreadable_aux_image_never_becomes_a_roleplay_guess(pipeline, answer):
    scheduler, cfg, control, services, _, _, net, _, complete = pipeline
    cfg.set("screen_awareness_model_mode", "aux")
    control.aux_answer = answer
    assert scheduler.trigger_screen_awareness_now()
    assert complete() == "vision_unavailable"
    assert [request[0] for request in net] == ["aux"]
    services.present_screen.assert_not_called()
    scheduler._speak_tts_text.assert_not_called()


def test_visual_request_does_not_turn_local_game_guess_into_screen_evidence(pipeline, monkeypatch):
    scheduler, _, _, _, _, _, net, _, complete = pipeline
    monkeypatch.setattr(vision, "current_desktop_state", lambda: {
        "state": "gaming", "label": "打游戏", "confidence": 0.88,
        "reason": "title guess", "process_name": "code.exe", "app_name": "Code",
    })
    assert scheduler.trigger_screen_awareness_now()
    assert complete() == "presented"
    content = net[0][2]["messages"][1]["content"]
    assert content[1]["type"] == "image_url"
    assert json.loads(content[0]["text"]) == {
        "application_context": {"process_name": "code.exe", "app_name": "Code"}
    }
