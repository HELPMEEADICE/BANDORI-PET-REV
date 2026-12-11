import copy
import json
import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPropertyAnimation
from PySide6.QtWidgets import QApplication

import bandori_chat.compact_ai_window as compact_module
from bandori_chat.compact_ai_window import (
    EXTERNAL_TASK_STALE_SECONDS,
    CompactAIWindow,
    _auto_hide_seconds_from_config,
)
from bandori_ui.native_pet_services import NativePetServices


class Config:
    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def load(self):
        pass

    def save(self):
        pass


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(compact_module, "time", fake)
    return fake


@pytest.fixture
def window(monkeypatch, clock):
    QApplication.instance() or QApplication([])
    db = Mock()
    db.get_last_conversation.return_value = None
    monkeypatch.setattr(compact_module, "DatabaseManager", lambda: db)
    cfg = Config({
        "compact_ai_window_enabled": True,
        "compact_ai_window_auto_hide": True,
        "compact_ai_window_auto_hide_seconds": 8,
    })
    win = CompactAIWindow("kasumi", Mock(), cfg)
    # Animations need a running event loop; the logic under test does not.
    monkeypatch.setattr(win, "_fade_supported", lambda: False)
    yield win, cfg, clock
    win._auto_hide_timer.stop()
    win._hover_reveal_timer.stop()
    win.hide()
    win.deleteLater()


def _expire(win, clock, seconds=8):
    clock.now += seconds
    win._on_auto_hide_timeout()


def test_auto_hide_seconds_are_clamped():
    assert _auto_hide_seconds_from_config(0) == 1
    assert _auto_hide_seconds_from_config(10_000) == 600
    assert _auto_hide_seconds_from_config("bad") == 8
    assert _auto_hide_seconds_from_config(float("inf")) == 8


def test_idle_window_hides_after_the_delay(window):
    win, _, clock = window
    win.reveal()
    assert win.isVisible()
    assert win._auto_hide_timer.isActive()
    _expire(win, clock)
    assert not win.isVisible()
    assert win.windowOpacity() == 1.0


def test_early_timeout_waits_for_the_remaining_delay(window):
    win, _, clock = window
    win.reveal()
    clock.now += 3
    win.note_activity()
    _expire(win, clock, seconds=5)
    assert win.isVisible()
    assert win._auto_hide_timer.isActive()
    # Qt's default coarse timer can round its real deadline on each platform.
    # Check the requested delay against the fake clock instead.
    assert win._auto_hide_timer.interval() == 3000
    _expire(win, clock, seconds=2)
    assert win.isVisible()
    _expire(win, clock, seconds=1)
    assert not win.isVisible()


def test_disabled_auto_hide_never_hides(window):
    win, cfg, clock = window
    cfg.data["compact_ai_window_auto_hide"] = False
    win.reveal()
    assert not win._auto_hide_timer.isActive()
    _expire(win, clock, seconds=3600)
    assert win.isVisible()


@pytest.mark.parametrize("make_busy", [
    lambda win: win._input.setPlainText("draft"),
    lambda win: setattr(win, "_pointer_inside", True),
    lambda win: setattr(win, "_dragging", True),
    lambda win: setattr(win, "_worker", Mock()),
    lambda win: setattr(win, "_tts_worker", Mock()),
    lambda win: win.set_pet_hovered(True),
])
def test_busy_states_keep_the_window_visible(window, make_busy):
    win, _, clock = window
    win.reveal()
    make_busy(win)
    _expire(win, clock, seconds=60)
    assert win.isVisible()
    assert win._auto_hide_timer.isActive()


def test_hide_waits_a_full_delay_after_becoming_idle(window):
    win, _, clock = window
    win.reveal()
    win._worker = Mock()
    _expire(win, clock, seconds=60)
    win._worker = None
    _expire(win, clock, seconds=4)
    assert win.isVisible()
    _expire(win, clock, seconds=4)
    assert not win.isVisible()


def test_failed_tts_request_does_not_pin_the_window(window):
    win, _, clock = window
    win.reveal()
    # A TTS error leaves the playing marker behind with no request or audio.
    win._tts_playing_character = "kasumi"
    _expire(win, clock)
    assert not win.isVisible()


def test_external_task_keeps_window_until_done(window):
    win, _, clock = window
    win.reveal()
    win.apply_ai_event({"state": "thinking", "text": "working"})
    _expire(win, clock, seconds=60)
    assert win.isVisible()
    win.apply_ai_event({"state": "done", "text": "finished"})
    _expire(win, clock)
    assert not win.isVisible()


def test_stale_external_task_stops_blocking(window):
    win, _, clock = window
    win.reveal()
    win.apply_ai_event({"state": "tool", "text": "running"})
    clock.now += EXTERNAL_TASK_STALE_SECONDS
    win._on_auto_hide_timeout()
    _expire(win, clock)
    assert not win.isVisible()


def test_hover_reveals_after_a_short_dwell(window):
    win, _, _ = window
    win.set_pet_hovered(True)
    assert not win.isVisible()
    assert win._hover_reveal_timer.isActive()
    win._hover_reveal_timer.timeout.emit()
    assert win.isVisible()


def test_hover_without_reveal_only_keeps_visible(window):
    win, _, _ = window
    win.set_pet_hovered(True, reveal=False)
    assert not win._hover_reveal_timer.isActive()


def test_brief_hover_does_not_reveal(window):
    win, _, _ = window
    win.set_pet_hovered(True)
    win.set_pet_hovered(False)
    assert not win._hover_reveal_timer.isActive()
    assert not win.isVisible()


@pytest.mark.parametrize("setting", [
    "compact_ai_window_enabled",
    "compact_ai_window_auto_hide",
    "compact_ai_window_show_on_hover",
])
def test_disabling_hover_reveal_cancels_pending_dwell(window, setting):
    win, cfg, _ = window
    win.set_pet_hovered(True)
    cfg.data[setting] = False
    win.apply_auto_hide_setting()
    assert not win._hover_reveal_timer.isActive()
    win._on_hover_reveal_timeout()
    assert not win.isVisible()


def test_disabling_auto_hide_cancels_a_pending_fade_out(window, monkeypatch):
    win, cfg, clock = window
    win.reveal()
    monkeypatch.setattr(win, "_fade_supported", lambda: True)
    _expire(win, clock)
    fade = win._fade_anim
    assert fade is not None
    cfg.data["compact_ai_window_auto_hide"] = False
    win.apply_auto_hide_setting()
    # A cancelled animation must not hide the now permanently visible window.
    assert fade.state() == QPropertyAnimation.State.Stopped
    assert win.windowOpacity() == 1.0
    assert win.isVisible()


def test_repeated_fades_release_finished_and_cancelled_animations(window, monkeypatch):
    win, _, _ = window
    monkeypatch.setattr(win, "_fade_supported", lambda: True)
    win.reveal()
    win._fade_anim.setCurrentTime(win._fade_anim.duration())
    for _ in range(5):
        win.conceal()
        win._fade_anim.setCurrentTime(win._fade_anim.duration() // 2)
        win.reveal()
        win._fade_anim.setCurrentTime(win._fade_anim.duration())
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not win.findChildren(QPropertyAnimation)


def test_conceal_keeps_output_text(window):
    win, _, clock = window
    win.reveal()
    win.apply_ai_event({"state": "done", "text": "keep me", "mode": "replace_raw"})
    _expire(win, clock)
    assert not win.isVisible()
    assert win._output.toPlainText() == "keep me"


@pytest.fixture
def services(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *args: None)
    cfg = Config({
        "models": [{"character": "kasumi", "costume": "live_default", "pet_mode": "live2d"}],
        "compact_ai_window_enabled": True,
        "compact_ai_window_auto_hide": True,
    })
    service = NativePetServices(app, cfg, Mock(), Mock(), Mock())
    service.configure_models(copy.deepcopy(cfg.get("models")))
    overlay = Mock()
    overlay.isVisible.return_value = False
    overlay.width.return_value = 320
    overlay.height.return_value = 108
    monkeypatch.setattr(service, "_ensure_overlay", lambda char: overlay)
    monkeypatch.setattr(service, "_request_outfit_description", lambda char: None)
    yield service, cfg, overlay
    service.close()
    service.deleteLater()


def _native_event(kind, data=None):
    return {"character": "kasumi", "costume": "live_default", "event": kind, "data": data or {}}


def test_ready_does_not_show_an_auto_hidden_overlay(services):
    service, _, overlay = services
    service.handle_event(_native_event("ready"))
    overlay.show.assert_not_called()


def test_ready_shows_overlay_when_auto_hide_is_off(services):
    service, cfg, overlay = services
    cfg.data["compact_ai_window_auto_hide"] = False
    service.handle_event(_native_event("ready"))
    overlay.show.assert_called_once()


def test_hover_event_reaches_the_overlay(services):
    service, _, overlay = services
    service.handle_event(_native_event("hover", {"inside": True}))
    overlay.set_pet_hovered.assert_called_once_with(True, reveal=True)


def test_hover_respects_show_on_hover_setting(services):
    service, cfg, overlay = services
    cfg.data["compact_ai_window_show_on_hover"] = False
    service.handle_event(_native_event("hover", {"inside": True}))
    overlay.set_pet_hovered.assert_not_called()


def test_hover_is_ignored_without_auto_hide(services):
    service, cfg, overlay = services
    cfg.data["compact_ai_window_auto_hide"] = False
    service.handle_event(_native_event("hover", {"inside": True}))
    overlay.set_pet_hovered.assert_not_called()


def test_hover_exit_updates_existing_overlay_while_auto_hide_is_disabled(services):
    service, cfg, overlay = services
    service._overlays["kasumi"] = overlay
    cfg.data["compact_ai_window_auto_hide"] = False
    service.handle_event(_native_event("hover", {"inside": False}))
    overlay.set_pet_hovered.assert_called_once_with(False, reveal=False)


def test_ai_event_reveals_the_overlay(services):
    service, _, overlay = services
    service.handle_line('AI_EVENT\t{"state":"thinking","text":"hi"}')
    overlay.reveal.assert_called_once()
    overlay.apply_ai_event.assert_called_once()


def test_settings_keep_auto_hidden_overlay_hidden(services):
    service, _, overlay = services
    service._overlays["kasumi"] = overlay
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":true}')
    overlay.show.assert_not_called()
    overlay.apply_auto_hide_setting.assert_called_once()


@pytest.fixture
def bubble(window, tmp_path):
    from bandori_core.database_manager import DatabaseManager
    win, cfg, clock = window
    cfg.data.update(compact_ai_window_enabled=False, llm_compact_history_message_limit=2,
                    llm_api_url="https://main.invalid", llm_api_key="key", llm_model_id="main")
    win._db = DatabaseManager(tmp_path / "history.db")
    conv = win._db.create_conversation(win._character, "test", win._chat_user_key)
    win._db.add_message(conv, "user", "earlier")
    ctx = dict(character=win._character, user_key=win._chat_user_key, conv_id=conv, request=19,
               deadline=clock.monotonic() + 50)
    yield win, cfg, ctx, clock
    win._db.close()


def test_passive_bubble_full_timeout_and_hover(bubble):
    win, cfg, ctx, _ = bubble
    assert win.present_screen(ctx, "a thought", lambda: None) == "presented"
    assert win.isVisible() and win._input_shell.isHidden()
    win._pointer_inside = True
    win._expire_bubble(win._bubble_token, win._bubble_timer_generation)
    assert win.isVisible()
    win._pointer_inside = False
    win._expire_bubble(win._bubble_token, win._bubble_timer_generation)
    assert not win.isVisible() and not win._output.toPlainText()
    assert not cfg.get("compact_ai_window_enabled")


@pytest.mark.parametrize("first", [True, False])
def test_click_repair_and_reply_with_minimum_history(bubble, monkeypatch, first):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, clock = bubble
    if first:
        win._db.delete_conversation(ctx["conv_id"])
        ctx["conv_id"] = None
    add = win._db.add_screen_assistant
    monkeypatch.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
    assert win.present_screen(ctx, "real preceding line", lambda: None) == "history_failed"
    old = win._bubble_token, win._bubble_timer_generation
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    assert win.presentation_mode == "ephemeral_reply" and not win._input_shell.isHidden()
    win._input.setPlainText("my draft")
    win.send_message()
    assert win._input.toPlainText() == "my draft" and win._worker is None and win._pending_assistant
    monkeypatch.setattr(win._db, "add_screen_assistant", add)
    monkeypatch.setattr(win, "_handle_local_memory_command", lambda text: False)
    monkeypatch.setattr(compact_module, "build_system_prompt", lambda *args: "system")
    monkeypatch.setattr(compact_module, "build_relationship_context", lambda *args: "")
    monkeypatch.setattr(win, "_use_responses_api", lambda _: False)
    llm = Mock(); monkeypatch.setattr(compact_module, "LLMStreamWorker", llm)
    win.send_message()
    messages = llm.call_args.args[3][1:]
    assert [m["role"] for m in messages] == ["assistant", "user"]
    assert messages[0]["content"] == "real preceding line" and messages[1]["content"].startswith("my draft")
    assert [m["role"] for m in win._db.get_messages(win._conv_id, limit=2)] == ["assistant", "user"]
    win._set_output_text("new answer")
    win._expire_bubble(*old)
    assert win.isVisible() and win._output.toPlainText() == "new answer"
    win._worker = None
    win._after_reply()
    win._input.clearFocus()
    win._pointer_inside = False
    _expire(win, clock, 12)
    assert not win.isVisible() and not cfg.get("compact_ai_window_enabled")


@pytest.mark.parametrize("invalidate", ["conversation", "user", "character", "clear", "delete", "expire"])
def test_failed_history_never_moves_to_other_context(bubble, monkeypatch, invalidate):
    win, cfg, ctx, _ = bubble
    add = win._db.add_message
    with monkeypatch.context() as p:
        p.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
        assert win.present_screen(ctx, "private line", lambda: None) == "history_failed"
    if invalidate == "conversation":
        new = win._db.create_conversation(ctx["character"], "other", ctx["user_key"])
        add(new, "user", "different chat")
        win._conv_id = new
    elif invalidate == "user":
        cfg.set("user_name","other")
    elif invalidate == "character":
        win.set_character("other")
    elif invalidate == "clear":
        win._db.delete_messages_from(ctx["conv_id"], win._db.get_messages(ctx["conv_id"])[0]["id"])
    elif invalidate == "delete":
        win._db.delete_conversation(ctx["conv_id"])
    else:
        win._expire_bubble(win._bubble_token, win._bubble_timer_generation)
    llm = Mock(); monkeypatch.setattr(compact_module, "LLMStreamWorker", llm)
    if win._pending_assistant:
        win._input.setPlainText("draft")
        win.send_message()
        assert win._input.toPlainText() == "draft"
    assert win._pending_assistant is None
    llm.assert_not_called()

def test_leaving_latest_private_chat_discards_its_failed_bubble(bubble, services, monkeypatch):
    from chat_window.chat_window import ChatWindow

    win, _, ctx, _ = bubble
    service, _, _ = services
    user, char, older = ctx["user_key"], ctx["character"], ctx["conv_id"]
    recent = win._db.create_conversation(char, "recent", user)
    win._db.add_message(recent, "user", "latest message")
    service._overlays[char] = win
    with monkeypatch.context() as p:
        p.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
        assert win.present_screen(dict(ctx, conv_id=recent), "unsaved bubble", lambda: None) == "history_failed"

    for unrelated in [(user, char, older), ("other user", char, recent), (user, "other character", recent)]:
        service.conversation_left(*unrelated)
        assert win.isVisible() and win._pending_assistant is not None

    chat = Mock(_conv_id=recent)
    chat._chat_context_change_blocked.return_value = False
    departed = user, char, chat._conv_id
    ChatWindow._switch_conversation(chat, older)
    assert chat._conv_id == older and win._db.get_last_conversation(char, user)["id"] == recent
    service.conversation_left(*departed)

    # The DB is writable again and its latest conversation hasn't changed. Only
    # the departure notification prevents the send-time repair from inserting.
    win._repair_before_reply()
    assert not win.isVisible() and win._pending_assistant is None
    assert [m["content"] for m in win._db.get_messages(recent)] == ["latest message"]
    assert [m["content"] for m in win._db.get_messages(older)] == ["earlier"]



def test_manual_no_auto_hide_survives_proactive_ttl(bubble):
    win, cfg, ctx, clock = bubble
    cfg.data.update(compact_ai_window_enabled=True, compact_ai_window_auto_hide=False)
    win.reveal()
    win._input.clearFocus()
    assert win.present_screen(ctx, "visible", lambda: None) == "presented"
    win._expire_bubble(win._bubble_token, win._bubble_timer_generation)
    assert win.isVisible() and not win._input_shell.isHidden()


@pytest.mark.parametrize("exit_path", ["esc", "hide", "disable", "identity"])
def test_temporary_exit_restores_and_sends_only_same_chat_draft(bubble, monkeypatch, exit_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, _ = bubble
    assert win.present_screen(ctx, "hello", lambda: None) == "presented"
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    win._input.setPlainText("unsent")
    if exit_path == "esc":
        QTest.keyClick(win._input, Qt.Key.Key_Escape)
    elif exit_path == "identity":
        win.set_character("other")
        other = dict(ctx, character="other", conv_id=None, request=20)
        assert win.present_screen(other, "different chat", lambda: None) == "presented"
        QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
        assert not win._input.toPlainText()
        win._input.setPlainText("other user's draft")
        win.set_character(ctx["character"])
    else:
        from types import SimpleNamespace
        service = SimpleNamespace(roles={ctx["character"]: {"instance": "pet", "visible": True}},
                                  _overlays={ctx["character"]: win}, screen_conditions_changed=Mock(),
                                  _sync_music=Mock(), cfg=cfg)
        if exit_path == "hide":
            for visible in [False, True]:
                NativePetServices.handle_event(service, dict(character=ctx["character"], instance="pet",
                    event="presentation", data={"visible": visible, "pressed": False}))
        else:
            for enabled in [False, True]:
                cfg.set("screen_awareness_enabled", enabled)
                NativePetServices.handle_line(service, "SETTINGS\t" + json.dumps({"screen_awareness_enabled": enabled}))
    assert not win.isVisible() and not win.screen_busy()
    assert win.present_screen(dict(ctx, request=20), "next bubble", lambda: None) == "presented"
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    assert win._input.toPlainText() == "unsent"
    monkeypatch.setattr(win, "_handle_local_memory_command", lambda text: False)
    monkeypatch.setattr(compact_module, "build_system_prompt", lambda *args: "system")
    monkeypatch.setattr(compact_module, "build_relationship_context", lambda *args: "")
    monkeypatch.setattr(win, "_use_responses_api", lambda _: False)
    worker = Mock()
    monkeypatch.setattr(compact_module, "LLMStreamWorker", worker)
    win.send_message()
    worker.return_value.start.assert_called_once()
    assert win._db.get_messages(ctx["conv_id"], limit=1)[0]["content"] == "unsent"
    win._worker = None
    assert not cfg.get("compact_ai_window_enabled")


@pytest.mark.parametrize("change", ["none", "hide", "delete", "replaced", "user", "character", "cleared"])
def test_first_failed_insert_parks_draft_at_exact_empty_conversation(bubble, monkeypatch, change):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, _ = bubble
    if change != "cleared":
        win._db.delete_conversation(ctx["conv_id"])
        ctx["conv_id"] = None
    with monkeypatch.context() as patch:
        patch.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
        assert win.present_screen(ctx, "failed preceding line", lambda: None) == "history_failed"
        original = win._conv_id
        QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
        win._input.setPlainText("exact draft")
        win.send_message()
        assert win._worker is None
        if change == "hide":
            win.invalidate_screen_history()
        else:
            QTest.keyClick(win._input, Qt.Key.Key_Escape)
    assert not win.isVisible() and win._pending_assistant is None
    if change == "delete":
        win._db.delete_conversation(original)
    elif change == "replaced":
        win._db.create_conversation(ctx["character"], "replacement", ctx["user_key"])
    elif change == "cleared":
        win._db.delete_messages_from(original, win._db.get_messages(original)[0]["id"])
    elif change == "character":
        ctx["character"] = "other"
        win.set_character("other")
    elif change == "user":
        cfg.set("user_name", "other")
        ctx["user_key"] = "other"
    assert win._db.get_last_conversation(ctx["character"], ctx["user_key"]) is None
    assert not win._db.get_conversations(ctx["character"], ctx["user_key"])
    assert win.present_screen(dict(ctx, conv_id=None, request=20), "new preceding line", lambda: None) == "presented"
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    same = change in {"none", "hide"}
    assert (win._conv_id == original) == same
    assert win._input.toPlainText() == ("exact draft" if same else "")
    assert [m["content"] for m in win._db.get_messages(win._conv_id)] == ["new preceding line"]


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("on_repair", [False, True])
def test_newer_conversation_between_empty_claim_check_and_insert(bubble, tmp_path, monkeypatch, populated, on_repair):
    from contextlib import closing
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from bandori_core.database_manager import DatabaseManager
    win, _, ctx, _ = bubble
    win._db.delete_conversation(ctx["conv_id"])
    ctx["conv_id"] = None
    with monkeypatch.context() as p:
        p.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
        assert win.present_screen(ctx, "not recorded", lambda: None) == "history_failed"
    original = win._conv_id
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    win._input.setPlainText("private to the original conversation")
    QTest.keyClick(win._input, Qt.Key.Key_Escape)

    with closing(DatabaseManager(tmp_path / "history.db")) as other:
        replacements = []
        def interleave():
            assert win._conv_id == original  # Precheck selected the parked empty conversation.
            new = other.create_conversation(ctx["character"], "full chat", ctx["user_key"])
            replacements.append(new)
            if populated:
                other.add_message(new, "user", "different context")
        if on_repair:
            with monkeypatch.context() as p:
                p.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
                assert win.present_screen(dict(ctx, request=20), "late bubble", lambda: None) == "history_failed"
            interleave()
            QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
        else:
            assert win.present_screen(dict(ctx, request=20), "late bubble", interleave) == "changed"
        new, = replacements
        assert not win.isVisible() and not win._input.toPlainText()
        assert not other.get_messages(original)
        assert [m["content"] for m in other.get_messages(new)] == (["different context"] if populated else [])
        other.delete_conversation(new)

    # Even if the replacement disappears, the rejected draft cannot resurrect.
    assert win.present_screen(dict(ctx, request=21), "next bubble", lambda: None) == "presented"
    QTest.mouseClick(win._output.viewport(), Qt.MouseButton.LeftButton)
    assert win._conv_id != original and not win._input.toPlainText()


@pytest.mark.parametrize("width", [260, 440])
def test_speech_bubble_keeps_long_text_and_composer_clear_of_tail(bubble, width):
    win, cfg, ctx, _ = bubble
    text = "这段说明还挺长的，不过慢慢整理就能看清思路。" * 6
    win.fit_to_width(width)
    assert win.present_screen(ctx, text, lambda: None) == "presented"
    QApplication.processEvents()
    assert win._output.toPlainText() == text
    assert win._output.geometry().bottom() < win.height() - 23
    assert win._speech_path().boundingRect().bottom() > win._output.geometry().bottom()
    win._open_bubble_reply()
    QApplication.processEvents()
    assert not win._input_shell.isHidden()
    assert win._input_shell.geometry().bottom() < win.height() - 23
    win._input.setPlainText("待发送的草稿")
    win._end_temporary()
    cfg.set("compact_ai_window_enabled", True)
    win.reveal()
    assert win.presentation_mode == "manual" and not win._input_shell.isHidden()
