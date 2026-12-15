import copy
import json
import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPropertyAnimation, QThread, Signal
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

    def saved_values(self, keys):
        return {key: self.data[key] for key in keys if key in self.data}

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
    from bandori_core.owned_processes import OwnedProcesses
    service = NativePetServices(app, cfg, Mock(), Mock(), Mock(), OwnedProcesses())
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


@pytest.mark.parametrize("auto_hide", [True, False])
@pytest.mark.parametrize("reply", [True, False])
def test_settings_promote_visible_bubble_without_rebinding(bubble, services, monkeypatch, auto_hide, reply):
    win, cfg, ctx, clock = bubble
    service, _, _ = services
    service.cfg = cfg
    service._overlays[win._character] = win
    monkeypatch.setattr(service, "_ensure_overlay", lambda char: win)
    cfg.set("compact_ai_window_auto_hide", auto_hide)
    assert win.present_screen(ctx, "original", lambda: None) == "presented"
    stale = win._bubble_token, win._bubble_timer_generation
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":false}')
    win.set_pet_hovered(True)
    win._on_hover_reveal_timeout()
    assert win.presentation_mode == "passive_bubble" and win.isVisible()
    win.set_pet_hovered(False)
    if reply:
        win._open_bubble_reply()
        win._input.setPlainText("draft")
    cfg.set("compact_ai_window_enabled", True)
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":true}')
    win._expire_bubble(*stale)
    assert win.presentation_mode == "manual" and win.isVisible() and win._input_shell.isVisible()
    assert win._output.toPlainText() == "original" and win._conv_id == ctx["conv_id"]
    assert win._auto_hide_timer.isActive() == auto_hide
    assert [m["content"] for m in win._db.get_messages(win._conv_id)] == ["earlier", "original"]
    if reply:
        assert win._input.toPlainText() == "draft"
        win._set_output_text("new answer")
        cfg.set("compact_ai_window_enabled", False)
        service.handle_line('SETTINGS\t{"compact_ai_window_enabled":false}')
        win._expire_bubble(*stale)
        assert win.presentation_mode == "ephemeral_reply" and win.isVisible()
        assert win._input.toPlainText() == "draft" and win._output.toPlainText() == "new answer"
    else:
        win._input.clearFocus()
        win._pointer_inside = False
        _expire(win, clock)
        assert win.isVisible() != auto_hide


def test_promoting_new_bubble_restores_parked_draft_for_exact_conversation(bubble):
    win, cfg, ctx, _ = bubble
    assert win.present_screen(ctx, "first", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("parked")
    win._end_temporary()
    assert win.present_screen(dict(ctx, request=20), "second", lambda: None) == "presented"
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    assert win._conv_id == ctx["conv_id"] and win._input.toPlainText() == "parked"
    assert win._output.toPlainText() == "second" and win.presentation_mode == "manual"


@pytest.mark.parametrize("context", ["same", "new_chat", "other_user", "other_character", "unclaimed"])
def test_explicit_persistent_reopen_after_reply_toggle_escape(bubble, monkeypatch, context):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, _ = bubble
    if context == "unclaimed":
        win._db.delete_conversation(ctx["conv_id"])
        ctx["conv_id"] = None
        monkeypatch.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError()))
    result = win.present_screen(ctx, "first", lambda: None)
    assert result == ("history_failed" if context == "unclaimed" else "presented")
    win._open_bubble_reply()
    win._input.setPlainText("private unsent")
    cfg.set("compact_ai_window_auto_hide", False)
    def toggle(enabled):
        cfg.set("compact_ai_window_enabled", enabled)
        win.apply_compact_setting(enabled)
    toggle(True)
    toggle(False)
    QTest.keyClick(win._input, Qt.Key.Key_Escape)
    assert not win.isVisible() and not win._input.toPlainText()
    if context == "new_chat":
        conv = win._db.create_conversation(ctx["character"], "new chat", ctx["user_key"])
        win._db.add_message(conv, "user", "different conversation")
    elif context == "other_user":
        cfg.set("user_name", "different user")
    elif context == "other_character":
        win.set_character("other")
    toggle(True)
    assert win.isVisible() and win._input_shell.isVisible() and win.presentation_mode == "manual"
    assert win._input.toPlainText() == ("private unsent" if context == "same" else "")
    if context == "same":
        assert win._conv_id == ctx["conv_id"]


@pytest.fixture
def saved_context(bubble, services, tmp_path, monkeypatch):
    from bandori_core.config_manager import ConfigManager
    win, initial, ctx, _ = bubble
    user = ctx["user_key"]
    path = tmp_path / "saved.json"
    editor = ConfigManager(path)
    assert editor.save(patch={**initial.data, "active_user_profile": user,
                              "user_profiles": [{"key": user, "name": "A"}, {"key": "B", "name": "B"}]})
    cfg = ConfigManager(path)
    win._cfg = cfg
    service, _, _ = services
    service.cfg = cfg
    service._overlays[win._character] = win
    worker = Mock()
    worker.return_value.isRunning.return_value = False
    monkeypatch.setattr(compact_module, "LLMStreamWorker", worker)
    monkeypatch.setattr(compact_module, "build_system_prompt", lambda *_: "system")
    monkeypatch.setattr(compact_module, "build_relationship_context", lambda *_: "")

    def select(key):
        editor.set_active_user_profile(key)
        assert editor.save()

    def notify():
        keys = ("user_profiles", "user_name", "active_user_profile")
        cfg.adopt_committed(cfg.saved_values(keys))
        service.handle_line("SETTINGS\t" + json.dumps(list(keys)))

    cfg.set("fps", 59)  # Reading committed settings must not replace unrelated pending changes.
    return win, cfg, ctx, path, select, notify, worker


@pytest.fixture
def saved_reply(saved_context):
    win, _, ctx, *_ = saved_context
    assert win.present_screen(ctx, "only A", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("A reply")
    return saved_context


@pytest.mark.parametrize("surface", ["still_visible", "replaced", "invalidated"])
def test_focused_empty_composer_after_proactive_expiry(saved_context, surface):
    from PySide6.QtTest import QTest
    win, cfg, ctx, _, select, notify, worker = saved_context
    cfg.set("compact_ai_window_enabled", True)
    win.reveal()
    win._input.clearFocus()
    assert win.present_screen(ctx, "A visible line", lambda: None) == "presented"
    win.activateWindow()
    assert QTest.qWaitForWindowActive(win)
    win._input.setFocus()
    assert win._input.hasFocus() and not win._input.toPlainText()
    win._expire_bubble(win._bubble_token, win._bubble_timer_generation)
    assert win.isVisible() and win._output.toPlainText() == "A visible line"
    if surface == "replaced":
        win.apply_ai_event({"state": "done", "text": "unrelated", "mode": "replace_raw"})
        assert win._output.toPlainText() == "unrelated"
    elif surface == "invalidated":
        win.invalidate_screen_history()
        assert not win._output.toPlainText()

    QTest.keyClicks(win._input, "edited text")
    select("B")  # The settings process commits first; the owner still has A.
    win.send_message()
    if surface == "still_visible":
        worker.assert_not_called()
        assert not win._input.toPlainText()
        assert win._db.get_last_conversation(ctx["character"], "B") is None
        assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier", "A visible line"]
        notify()
        select(ctx["user_key"])
        notify()
        assert win._input.toPlainText() == "edited text"
        win.send_message()
        target = ctx["conv_id"]
        assert cfg.get("fps") == 59
    else:
        # No reply existed until after the proactive output was gone: ordinary manual send.
        target = win._db.get_last_conversation(ctx["character"], "B")["id"]
        assert target != ctx["conv_id"]
    worker.return_value.start.assert_called_once()
    assert win._db.get_messages(target, limit=1)[0]["content"] == "edited text"
    win._worker = None


@pytest.mark.parametrize(("enabled", "include"), [(False, True), (True, False), (True, True)])
def test_owned_message_content_follows_receiver_commit(saved_context, monkeypatch, enabled, include):
    from bandori_core.config_manager import ConfigManager
    from bandori_core.relationship_memory import build_relationship_context
    from bandori_llm import llm_manager

    win, cfg, ctx, path, _, _, worker = saved_context
    char, user = ctx["character"], ctx["user_key"]
    editor = ConfigManager(path)
    def content(label):
        return {
            "user_profiles": [{"key": user, "name": label + "-name"}],
            "pov_mode": "custom", "pov_custom_prompt": label + "-pov",
            "llm_custom_system_prompt": label + "-system",
            "character_persona_active": {char: "fixture"},
            "character_persona_presets": {char: [{"id": "fixture", "prompt": label + "-persona"}]},
        }
    assert editor.save(patch={**content("cached"), "chat_integration_enabled": True,
                              "chat_integration_include_context": True, "llm_compact_history_message_limit": 6})
    cfg.load()
    cfg.set("fps", 59)
    monkeypatch.setattr(llm_manager, "_build_event_context", lambda _: "")
    monkeypatch.setattr(llm_manager, "_get_character_md_prompt", lambda _: "")
    monkeypatch.setattr(compact_module, "build_system_prompt", llm_manager.build_system_prompt)
    monkeypatch.setattr(compact_module, "build_relationship_context", build_relationship_context)
    win._db.add_character_memory(char, user, "manual", "A-memory")
    win._db.add_character_memory(char, "B", "manual", "B-private-memory")
    win._db.add_external_chat_message(dict(platform="fixture", thread_id="one", chat_type="private",
                                           text="EXTERNAL-PRIVATE-BODY", sender_name="sender"))
    fetch = Mock(wraps=win._db.external_chat_context_text)
    monkeypatch.setattr(win._db, "external_chat_context_text", fetch)
    assert win.present_screen(ctx, "preceding line", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("edited reply")

    url = "https://new-content.fixture.invalid"
    assert editor.save(patch={**content("committed"), "llm_api_url": url,
                              "llm_compact_history_message_limit": 2, "chat_integration_enabled": enabled,
                              "chat_integration_include_context": include})
    win.send_message()  # No IPC. Capture the actual outbound messages, not an estimate.
    worker.return_value.start.assert_called_once()
    args = worker.call_args.args
    assert args[0] == url
    system, assistant, last = args[3]
    assert assistant == {"role": "assistant", "content": "preceding line"}
    assert last["role"] == "user" and last["content"].startswith("edited reply")
    for suffix in ("system", "persona", "pov", "name"):
        assert "committed-" + suffix in system["content"] and "cached-" + suffix not in system["content"]
    assert "committed-name" in last["content"] and "A-memory" in last["content"]
    assert "B-private-memory" not in last["content"]
    assert fetch.call_count == int(enabled and include)
    assert ("EXTERNAL-PRIVATE-BODY" in last["content"]) == (enabled and include)

    # An independent preview still uses the live window's history limit and privacy settings.
    preview = win._build_messages()
    assert preview[1] == {"role": "user", "content": "earlier"}
    assert "cached-persona" in preview[0]["content"] and "EXTERNAL-PRIVATE-BODY" in preview[-1]["content"]
    assert cfg.get("fps") == 59 and cfg.get("llm_api_url") == "https://main.invalid"
    win._worker = None


def test_missing_committed_receiver_does_not_repair_until_model_send(saved_context, monkeypatch):
    from bandori_core.config_manager import ConfigManager
    win, _, ctx, path, _, _, worker = saved_context
    with monkeypatch.context() as p:
        p.setattr(win._db, "add_screen_assistant", Mock(side_effect=OSError("fixture unavailable")))
        assert win.present_screen(ctx, "pending assistant", lambda: None) == "history_failed"
    assert win.isVisible() and win._output.toPlainText() == "pending assistant"
    win._open_bubble_reply()
    editor = ConfigManager(path)
    assert editor.save(patch={"llm_model_id": ""})
    win._input.setPlainText("keep this reply")
    win.send_message()
    worker.assert_not_called()
    assert win._input.toPlainText() == "keep this reply"
    assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier"]
    assert editor.save(patch={"llm_model_id": "repaired-model"})
    win.send_message()
    worker.return_value.start.assert_called_once()
    assert worker.call_args.args[2] == "repaired-model"
    assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == [
        "earlier", "pending assistant", "keep this reply",
    ]
    win._worker = None


def test_owned_local_command_still_works_without_model(saved_reply):
    from bandori_core.config_manager import ConfigManager
    win, _, ctx, path, _, _, worker = saved_reply
    assert ConfigManager(path).save(patch={"llm_model_id": ""})
    win._input.setPlainText("@remember local-only fixture")
    win.send_message()
    worker.assert_not_called()
    assert not win._input.toPlainText()
    memories = win._db.get_character_memories(ctx["character"], ctx["user_key"])
    assert any("local-only fixture" in m["content"] for m in memories)
    assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier", "only A"]


@pytest.mark.parametrize("incomplete", [False, True])
def test_owned_send_uses_committed_receivers_without_notification(saved_reply, monkeypatch, incomplete):
    from bandori_core.config_manager import ConfigManager
    from bandori_tools.mcp_bridge import mcp_native_tools
    win, cfg, ctx, path, _, _, old_worker = saved_reply
    win._input.setPlainText("edited before receiver switch")
    editor = ConfigManager(path)
    url = "https://api.openai.com.fixture.invalid/v1"
    aux = "https://aux.fixture.invalid/v1"
    speech = "https://speech.fixture.invalid"
    server = dict(label="fixture", transport="http", url="https://tool.fixture.invalid",
                  authorization="synthetic-tool-token", require_approval="never")
    assert editor.save(patch={
        "llm_api_url": url, "llm_api_key": "new-key", "llm_model_id": "" if incomplete else "new-model",
        "llm_api_mode": "responses", "llm_aux_api_url": aux, "llm_aux_api_key": "aux-key",
        "llm_aux_model_id": "aux-model", "llm_mcp_enabled": True, "llm_mcp_use_native": True,
        "llm_mcp_servers": [server], "tts_enabled": True, "tts_api_url": speech,
    })
    responses, memory, tts = Mock(), Mock(), Mock()
    memory.return_value = _SignalRequest()
    memory.return_value.isRunning.return_value = tts.return_value.isRunning.return_value = False
    responses.return_value.token_usage = None
    monkeypatch.setattr(compact_module, "ResponsesStreamWorker", responses)
    monkeypatch.setattr(compact_module, "NonStreamWorker", memory)
    monkeypatch.setattr(compact_module, "TTSRequestWorker", tts)
    monkeypatch.setattr(compact_module, "_TTS_AVAILABLE", True)
    if incomplete:
        win.send_message()
        old_worker.assert_not_called()
        responses.assert_not_called()
        assert win._input.toPlainText() == "edited before receiver switch"
        assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier", "only A"]
        assert editor.save(patch={"llm_model_id": "new-model"})

    assert cfg.get("llm_api_url") == "https://main.invalid"
    win.send_message()
    old_worker.assert_not_called()
    responses.return_value.start.assert_called_once()
    assert responses.call_args.args[:3] == (url, "new-key", "new-model")
    assert responses.call_args.args[3][-1]["content"].startswith("edited before receiver switch")
    tools = responses.call_args.kwargs["tool_config"]
    assert mcp_native_tools(tools) == [dict(type="mcp", server_label="fixture", require_approval="never",
                                            server_url=server["url"], authorization=server["authorization"])]
    assert win._db.get_messages(ctx["conv_id"], limit=1)[0]["content"] == "edited before receiver switch"
    monkeypatch.setattr(win, "sender", lambda: responses.return_value)
    win._db.add_character_memory(ctx["character"], ctx["user_key"], "manual", "turn-owner-memory")
    win._db.add_character_memory(ctx["character"], "B", "manual", "unrelated-private-memory")
    cfg.set_active_user_profile("B")  # A later live change cannot redirect this turn's auxiliary context.
    win._on_response_finished("reply", "", [])
    memory.return_value.start.assert_called_once()
    assert memory.call_args.args[:3] == (aux, "aux-key", "aux-model")
    payload = memory.call_args.args[3][-1]["content"]
    assert "turn-owner-memory" in payload and "unrelated-private-memory" not in payload
    tts.return_value.start.assert_called_once()
    tts_settings = tts.call_args.args[4]
    assert (tts_settings["tts_api_url"], tts_settings["llm_aux_api_url"]) == (speech, aux)
    assert cfg.get("fps") == 59 and cfg.get("llm_api_url") == "https://main.invalid"


class _SignalRequest(QThread):
    chunk_received = Signal(str, str)
    finished = Signal(str, str, list)
    error = Signal(str)
    audio_ready = Signal(int, int, bytes, str, object)
    token_usage = None

    def __init__(self):
        super().__init__()
        self.start = Mock()
        self.isRunning = Mock(return_value=False)


@pytest.fixture
def queued_requests(monkeypatch):
    groups = []
    for name in ("LLMStreamWorker", "NonStreamWorker", "TTSRequestWorker"):
        requests = []
        def create(*args, group=requests, **kwargs):
            request = _SignalRequest()
            group.append((request, args))
            return request
        monkeypatch.setattr(compact_module, name, create)
        groups.append(requests)
    return groups


def _deliver_signals():
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)


def _wait_for_output(win, expected):
    from PySide6.QtCore import QEventLoop, QTimer
    output = win._output
    if output.toPlainText() != expected:
        loop = QEventLoop()
        deadline = QTimer(loop)
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        def changed():
            if output.toPlainText() == expected:
                loop.quit()
        output.textChanged.connect(changed)
        try:
            deadline.start(1000)
            loop.exec()
        finally:
            output.textChanged.disconnect(changed)
    assert output.toPlainText() == expected


@pytest.mark.parametrize("outcome", ["finish", "overlap", "error", "deleted"])
def test_queued_turn_after_settings_rebind(saved_context, queued_requests, monkeypatch, outcome):
    from bandori_core.config_manager import ConfigManager
    win, cfg, ctx, path, select, notify, _ = saved_context
    models, memories, speech = queued_requests
    char, a = ctx["character"], ctx["conv_id"]
    assert ConfigManager(path).save(patch={"tts_enabled": True, "tts_streaming": True,
                                           "tts_language": "Chinese", "tts_translate_to_selected_language": False})
    player = Mock()
    player.is_idle.return_value = True
    monkeypatch.setattr(win, "_tts_player", player)
    monkeypatch.setattr(compact_module, "publish_lip_sync", Mock())
    emotion = Mock()
    monkeypatch.setattr(compact_module, "publish_emotion_behavior", emotion)
    actions = []
    win.action_triggered.connect(actions.append)

    select("B")
    notify()
    b = win._db.create_conversation(char, "B conversation", "B")
    win._db.add_message(b, "user", "B start")
    assert win.present_screen(dict(ctx, user_key="B", conv_id=b), "B line", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("B parked")
    win._end_temporary()
    select(ctx["user_key"])
    notify()
    assert win.present_screen(ctx, "A line", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("A request")
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    win.send_message()
    wa = models[0][0]
    wa.chunk_received.emit("A streaming", "A reasoning")
    _deliver_signals()
    _wait_for_output(win, "A streaming")
    assert win._output.toPlainText() == "A streaming"
    old_voice, voice_args = speech[0]
    wa.chunk_received.emit(" queued A", "")
    old_voice.audio_ready.emit(0, voice_args[1], b"old audio", "audio/wav", None)
    select("B")
    notify()  # Actual NativePetServices.handle_line invalidates the view and restores B.
    assert win._conv_id == b and win._input.toPlainText() == "B parked"
    win._input.setPlainText("B edited")
    win.apply_ai_event(dict(state="done", text="B surface", mode="replace_raw"))
    if outcome == "deleted":
        win._db.delete_conversation(a)
    if outcome == "overlap":
        win.send_message()
    output, hint = win._output.toPlainText(), win._input.placeholderText()
    if outcome == "error":
        wa.error.emit("old A error")
    else:
        wa.finished.emit("A final[smile]", "", [])
    _deliver_signals()
    assert win._output.toPlainText() == output and win._input.placeholderText() == hint
    assert win._input.toPlainText() == ("" if outcome == "overlap" else "B edited")
    assert not actions and not emotion.called and len(speech) == 1
    player.enqueue.assert_not_called()
    expected_b = ["B start", "B line"] + (["B edited"] if outcome == "overlap" else [])
    assert [r["content"] for r in win._db.get_messages(b)] == expected_b
    rows = win._db.get_messages(a)
    if outcome == "deleted":
        assert not rows and not win._db.get_last_conversation(char, ctx["user_key"])
    elif outcome == "error":
        assert [r["content"] for r in rows] == ["earlier", "A line", "A request"]
    else:
        assert [r["content"] for r in rows] == ["earlier", "A line", "A request", "A final"]
        assert rows[-1]["reasoning_content"] == "A reasoning"
        extractor, args = memories[0]
        assert "A request" in args[3][-1]["content"] and "B edited" not in args[3][-1]["content"]
        extractor.finished.emit('{"memories":[{"scope":"relationship","content":"A fact"}]}', "", [])
        _deliver_signals()
        assert [m["content"] for m in win._db.get_character_memories(char, ctx["user_key"])] == ["A fact"]
        assert not win._db.get_character_memories(char, "B")
    if outcome in ("deleted", "error"):
        assert not memories
    if outcome != "overlap":
        win.send_message()
    wb, b_args = models[1]
    assert b_args[3][-1]["content"].startswith("B edited")
    wb.chunk_received.emit("B streaming", "")
    wa.chunk_received.emit("stale A chunk", "")
    wa.finished.emit("duplicate A", "", [])
    wa.error.emit("stale A error")
    _deliver_signals()
    _wait_for_output(win, "B streaming")
    assert win._output.toPlainText() == "B streaming"
    wb.finished.emit("B final", "", [])
    _deliver_signals()
    assert win._output.toPlainText() == "B final"
    assert [r["content"] for r in win._db.get_messages(b)] == ["B start", "B line", "B edited", "B final"]
    assert win._db.get_messages(a) == rows


def test_queued_same_owner_turn_finishes_once(saved_reply, queued_requests):
    win, _, ctx, _, _, _, _ = saved_reply
    models, memories, _ = queued_requests
    win.send_message()
    worker = models[0][0]
    worker.finished.emit("same A final", "same A reasoning", [])
    worker.error.emit("late error")
    worker.finished.emit("late duplicate", "", [])
    assert win._output.toPlainText() == "..."
    _deliver_signals()
    assert win._output.toPlainText() == "same A final"
    rows = win._db.get_messages(ctx["conv_id"])
    assert [r["content"] for r in rows] == ["earlier", "only A", "A reply", "same A final"]
    assert rows[-1]["reasoning_content"] == "same A reasoning" and len(memories) == 1


def test_speech_filter_rebind_before_first_audio(saved_reply, queued_requests, monkeypatch):
    import asyncio
    from bandori_core.config_manager import ConfigManager
    win, cfg, ctx, path, select, notify, _ = saved_reply
    models, _, speech = queued_requests
    assert ConfigManager(path).save(patch={"tts_enabled": True, "tts_streaming": True, "tts_language": "Chinese"})
    monkeypatch.setattr(compact_module, "publish_lip_sync", Mock())
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    win.send_message()
    wa = models[0][0]
    wa.chunk_received.emit("[old", "")
    _deliver_signals()
    select("B")
    notify()
    win._input.setPlainText("B question")
    win.send_message()
    wb = models[1][0]
    wb.chunk_received.emit("[privateB", "")
    _deliver_signals()
    assert not speech
    select(ctx["user_key"])
    notify()
    wa.chunk_received.emit("heard A", "")
    wa.chunk_received.emit("[sm", "")
    wa.chunk_received.emit("ile] spoken", "")
    wa.finished.emit("heard A[smile] spoken", "", [])
    _deliver_signals()
    assert len(speech) == 1
    async def audio_deltas(source):
        return "".join([delta async for delta in source.deltas()])
    assert asyncio.run(asyncio.wait_for(audio_deltas(speech[0][1][2]), 2)) == "heard A spoken"


def test_same_user_new_conversation_notification_and_return_to_busy_target(saved_reply, queued_requests, services):
    win, cfg, ctx, _, select, notify, _ = saved_reply
    service, _, _ = services
    models, _, _ = queued_requests
    char, user, old = ctx["character"], ctx["user_key"], ctx["conv_id"]
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    win.send_message()
    new = win._db.create_conversation(char, "newer", user)
    win._db.add_message(new, "user", "new context")
    win._input.setPlainText("ordinary draft")
    service.handle_line('SETTINGS\t{"screen_awareness_enabled":false}')
    assert win._input.toPlainText() == "ordinary draft"
    win.send_message()
    assert len(models) == 2
    assert [m["content"] for m in win._db.get_messages(old)] == ["earlier", "only A", "A reply"]
    assert [m["content"] for m in win._db.get_messages(new)] == ["new context", "ordinary draft"]
    select("B")
    notify()
    select(user)
    notify()
    win._input.setPlainText("not a duplicate")
    win.send_message()
    assert len(models) == 2 and win._input.toPlainText() == "not a duplicate"
    assert [m["content"] for m in win._db.get_messages(new)] == ["new context", "ordinary draft"]
    models[0][0].finished.emit("old answer", "", [])
    models[1][0].finished.emit("new answer", "", [])
    _deliver_signals()
    assert win._output.toPlainText() == "new answer"
    assert win._db.get_messages(old, limit=1)[0]["content"] == "old answer"
    assert win._db.get_messages(new, limit=1)[0]["content"] == "new answer"
    win.send_message()
    assert len(models) == 3 and win._db.get_messages(new, limit=1)[0]["content"] == "not a duplicate"


@pytest.mark.parametrize("terminal", ["", "[smile]", "error"])
@pytest.mark.parametrize("deleted", [False, True])
def test_no_text_terminal_checks_original_conversation(saved_reply, queued_requests, monkeypatch, terminal, deleted):
    win, _, ctx, *_ = saved_reply
    models, memories, speech = queued_requests
    actions, emotion = [], Mock()
    win.action_triggered.connect(actions.append)
    monkeypatch.setattr(compact_module, "publish_emotion_behavior", emotion)
    relation = Mock(wraps=win._apply_relationship_update)
    monkeypatch.setattr(win, "_apply_relationship_update", relation)
    win.send_message()
    conversation = ctx["conv_id"]
    if deleted:
        win._db.delete_conversation(conversation)
    else:
        # Checking history or "latest" would discard a still-live, now empty target.
        rows = win._db.get_messages(conversation)
        win._db.delete_messages_from(conversation, rows[0]["id"])
    if terminal == "error":
        models[0][0].error.emit("terminal failure")
    else:
        models[0][0].finished.emit(terminal, "", [])
    _deliver_signals()
    assert not win._db.get_messages(conversation) and not speech
    if deleted:
        assert not actions and not emotion.called and not relation.called and not memories
        assert not win._output.toPlainText()
        assert win._db.get_last_conversation(ctx["character"], ctx["user_key"]) is None
    elif terminal == "error":
        assert "terminal failure" in win._output.toPlainText() and not memories
    else:
        assert relation.call_count == len(memories) == 1
        assert actions == (["smile"] if terminal else [])


@pytest.fixture
def active_audio_reply(saved_reply, queued_requests, monkeypatch):
    from bandori_core.config_manager import ConfigManager
    win, cfg, _, path, *_ = saved_reply
    assert ConfigManager(path).save(patch={"tts_enabled": True, "tts_streaming": True, "tts_language": "Chinese"})
    player = Mock()
    player.is_idle.return_value = True
    monkeypatch.setattr(win, "_tts_player", player)
    monkeypatch.setattr(compact_module, "publish_lip_sync", Mock())
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    idle_hint = win._input.placeholderText()
    win.send_message()
    _start_queued_speech(win, queued_requests, "already displayed")
    return saved_reply, queued_requests, player, idle_hint


def _start_queued_speech(win, requests, text):
    requests[0][-1][0].chunk_received.emit(text, "")
    _deliver_signals()
    voice = requests[2][-1][0]
    voice.start.assert_called_once()
    voice.isRunning.return_value = True
    voice.cancel = Mock(side_effect=lambda: setattr(voice.isRunning, "return_value", False))
    _wait_for_output(win, text)


@pytest.mark.parametrize("terminal", ["error", "", "[smile]"])
def test_terminal_read_failure_releases_own_audio_and_next_send(active_audio_reply, tmp_path, monkeypatch, terminal):
    import sqlite3
    from contextlib import closing
    saved, (models, memories, speech), player, idle_hint = active_audio_reply
    win, _, ctx, *_ = saved
    conversation = ctx["conv_id"]
    model, (voice, voice_args) = models[0][0], speech[0]
    assert win._output.toPlainText() == "already displayed" and win._input.placeholderText() != idle_hint
    win._input.setPlainText("my next question")
    actions, relation, emotion = [], Mock(wraps=win._apply_relationship_update), Mock()
    win.action_triggered.connect(actions.append)
    monkeypatch.setattr(win, "_apply_relationship_update", relation)
    monkeypatch.setattr(compact_module, "publish_emotion_behavior", emotion)
    player.reset_mock()
    # Fail the actual native SELECT on this disposable database, not the terminal handler or notify chain.
    with closing(sqlite3.connect(tmp_path / "history.db", isolation_level=None)) as editor:
        editor.execute("ALTER TABLE conversations RENAME TO unavailable_conversations")
        try:
            if terminal == "error":
                model.error.emit("do not display this model error")
            else:
                model.finished.emit(terminal, "do not persist this reasoning", [])
            voice.audio_ready.emit(0, voice_args[1], b"stale", "audio/wav", None)
            _deliver_signals()
        finally:
            editor.execute("ALTER TABLE unavailable_conversations RENAME TO conversations")
    voice.cancel.assert_called_once()
    player.stop.assert_called_once()
    player.enqueue.assert_not_called()
    assert win._output.toPlainText() == "already displayed"
    assert win._input.placeholderText() == idle_hint and win._input.toPlainText() == "my next question"
    assert not actions and not relation.called and not emotion.called and not memories
    assert [m["content"] for m in win._db.get_messages(conversation)] == ["earlier", "only A", "A reply"]
    win.send_message()
    assert len(models) == 2 and models[1][1][3][-1]["content"].startswith("my next question")
    models[1][0].finished.emit("next answer", "", [])
    _deliver_signals()
    assert win._output.toPlainText() == "next answer"
    assert [m["content"] for m in win._db.get_messages(conversation, limit=2)] == ["my next question", "next answer"]


def test_detached_model_error_leaves_busy_foreground_audio_and_draft(active_audio_reply, monkeypatch):
    saved, requests, player, _ = active_audio_reply
    win, _, ctx, _, select, notify, _ = saved
    models, memories, speech = requests
    select("B")
    notify()
    win._input.setPlainText("B question")
    win.send_message()
    _start_queued_speech(win, requests, "B stream")
    b = win._db.get_last_conversation(ctx["character"], "B")["id"]
    win._input.setPlainText("B pending")
    hint = win._input.placeholderText()
    player.reset_mock()
    voice, args = speech[-1]
    exists = Mock(wraps=win._db.conversation_exists)
    monkeypatch.setattr(win._db, "conversation_exists", exists)
    models[0][0].error.emit("old A failure")
    voice.audio_ready.emit(0, args[1], b"B audio", "audio/wav", None)
    _deliver_signals()
    exists.assert_not_called()
    voice.cancel.assert_not_called()
    player.stop.assert_not_called()
    player.enqueue.assert_called_once_with(b"B audio", "audio/wav", None)
    assert win._output.toPlainText() == "B stream" and win._input.placeholderText() == hint
    assert win._input.toPlainText() == "B pending" and not memories
    win.send_message()
    assert len(models) == 2 and win._input.toPlainText() == "B pending"
    models[1][0].finished.emit("B final", "", [])
    _deliver_signals()
    assert [m["content"] for m in win._db.get_messages(b)] == ["B question", "B final"]
    assert win._db.get_messages(ctx["conv_id"], limit=1)[0]["content"] == "A reply"
    assert win._output.toPlainText() == "B final" and win._input.toPlainText() == "B pending"


def _isolated_chat(tmp_path, monkeypatch):
    from bandori_core.database_manager import DatabaseManager
    QApplication.instance() or QApplication([])
    path = tmp_path / "destroy.db"
    monkeypatch.setattr(compact_module, "DatabaseManager", lambda: DatabaseManager(path))
    monkeypatch.setattr(compact_module, "build_system_prompt", lambda *_: "fixture")
    monkeypatch.setattr(compact_module, "build_relationship_context", lambda *_: "")
    cfg = Config(dict(llm_api_url="https://fixture.invalid", llm_api_key="fixture", llm_model_id="fixture"))
    return CompactAIWindow("fixture", Mock(), cfg), cfg, path


@pytest.mark.parametrize("transition", ["switch", "switch_back", "delete"])
@pytest.mark.parametrize("outcome", ["success", "error"])
def test_stale_compact_memory_result_is_not_written_to_new_character(
    tmp_path, queued_requests, monkeypatch, transition, outcome
):
    win, cfg, _ = _isolated_chat(tmp_path, monkeypatch)
    user = compact_module.user_key_from_config(cfg)
    analysis = Mock(wraps=win._apply_relationship_analysis)
    monkeypatch.setattr(win, "_apply_relationship_analysis", analysis)
    try:
        win._input.setPlainText("source")
        win.send_message()
        queued_requests[0][0][0].finished.emit("answer", "", [])
        _deliver_signals()
        extractor = queued_requests[1][0][0]
        if outcome == "success":
            extractor.finished.emit('{"memories":[{"scope":"relationship","content":"old fact"},'
                                    '{"scope":"user","content":"old profile"}]}', "", [])
        else:
            extractor.error.emit("late error")
        if transition == "delete":
            win._db.delete_conversation(win._conv_id)
        else:
            win.set_character("other")
            if transition == "switch_back":
                win.set_character("fixture")
        _deliver_signals()
        analysis.assert_not_called()
        for owner in ("fixture", "other", compact_module.GLOBAL_MEMORY_CHARACTER):
            assert not win._db.get_character_memories(owner, user)
    finally:
        win.close()


def test_switch_back_does_not_start_extraction_for_an_old_reply(tmp_path, queued_requests, monkeypatch):
    win, _, _ = _isolated_chat(tmp_path, monkeypatch)
    models, memories, _ = queued_requests
    try:
        win._input.setPlainText("before switch")
        win.send_message()
        win.set_character("other")
        win.set_character("fixture")
        models[0][0].finished.emit("old answer", "", [])
        _deliver_signals()
        assert not memories
        win._input.setPlainText("after switch")
        win.send_message()
        models[1][0].finished.emit("new answer", "", [])
        _deliver_signals()
        assert len(memories) == 1
        assert "after switch" in memories[0][1][3][-1]["content"]
    finally:
        win.close()


@pytest.mark.parametrize("outcome", ["success", "error"])
def test_close_waits_for_real_aux_after_business_receipt(tmp_path, queued_requests, monkeypatch, outcome):
    import gc
    import threading
    from contextlib import closing
    from bandori_core.database_manager import DatabaseManager
    from bandori_llm import llm_manager
    from shiboken6 import isValid
    win, cfg, path = _isolated_chat(tmp_path, monkeypatch)
    reached, release, cancelled, exited = (threading.Event() for _ in range(4))
    def reply(*args):
        if outcome == "error":
            raise ValueError("synthetic aux failure")
        return '{"memories":[{"scope":"relationship","content":"original fact"}]}', ""
    class HeldAux(llm_manager.NonStreamWorker):
        def run(self):
            try:
                super().run()  # Genuine NonStreamWorker success/error from inside its QThread.
                reached.set()
                release.wait()
                self.finished.emit('{"memories":[{"content":"late fact"}]}', "", [])
                self.error.emit("late error")
            finally:
                exited.set()

        def cancel(self):
            super().cancel()
            cancelled.set()
            release.set()

    monkeypatch.setattr(llm_manager, "nonstream_reply", reply)
    monkeypatch.setattr(compact_module, "NonStreamWorker", HeldAux)
    analysis = Mock(wraps=win._apply_relationship_analysis)
    monkeypatch.setattr(win, "_apply_relationship_analysis", analysis)
    win._input.setPlainText("source")
    win.send_message()
    queued_requests[0][0][0].finished.emit("answer", "", [])
    try:
        _deliver_signals()
        assert reached.wait(2)
        _deliver_signals()
        assert analysis.call_count == 1 and not exited.is_set()
        win.deleteLater()
        QCoreApplication.sendPostedEvents(win, QEvent.Type.DeferredDelete)
        assert cancelled.is_set() and exited.is_set() and not isValid(win)
    finally:
        release.set()
        if isValid(win):
            win.close()
    gc.collect()
    _deliver_signals()
    assert analysis.call_count == 1
    with closing(DatabaseManager(path)) as db:
        assert [r["content"] for r in db.get_character_memories("fixture", compact_module.user_key_from_config(cfg))] == (
            ["original fact"] if outcome == "success" else [])


def test_deferred_delete_with_live_thread_and_queued_results(tmp_path, queued_requests, monkeypatch):
    import gc
    import threading
    from shiboken6 import isValid
    from bandori_core.database_manager import DatabaseManager
    from contextlib import closing

    win, cfg, path = _isolated_chat(tmp_path, monkeypatch)
    win._input.setPlainText("first turn")
    win.send_message()
    first = queued_requests[0][0][0]
    first.finished.emit("persist before delete", "", [])
    _deliver_signals()
    extractor = queued_requests[1][0][0]
    started, release, stopped = threading.Event(), threading.Event(), threading.Event()
    class WaitingWorker(QThread):
        chunk_received = Signal(str, str)
        finished = Signal(str, str, list)
        error = Signal(str)

        def __init__(self, _url, _key, _model, _msgs, _thinking, parent, **_kwargs):
            super().__init__(parent)

        def run(self):
            started.set()
            release.wait()
            stopped.set()

        def cancel(self):
            release.set()

    monkeypatch.setattr(compact_module, "LLMStreamWorker", WaitingWorker)
    win._input.setPlainText("second turn")
    win.send_message()
    live, conv = win._worker, win._conv_id
    try:
        assert started.wait(2)
        live.chunk_received.emit("queued chunk", "")
        live.finished.emit("must not persist", "", [])
        extractor.finished.emit('{"memories":[{"content":"must not store"}]}', "", [])
        win.deleteLater()
        QCoreApplication.sendPostedEvents(win, QEvent.Type.DeferredDelete)
        assert stopped.is_set() and not isValid(win)
        extractor.error.emit("after destruction")
        _deliver_signals()
    finally:
        release.set()
        if isValid(live):
            live.wait()
        if isValid(win):
            win.close()
    # Drain Python finalizers too: a queued callable must not retain the deleted QWidget.
    del win, live
    gc.collect()
    QApplication.processEvents()
    with closing(DatabaseManager(path)) as db:
        assert [m["content"] for m in db.get_messages(conv)] == ["first turn", "persist before delete", "second turn"]
        assert not db.get_character_memories("fixture", compact_module.user_key_from_config(cfg))


@pytest.mark.parametrize("notify_first", [True, False])
def test_direct_proactive_reply_keeps_owner_through_promotion_without_escape(saved_reply, notify_first):
    win, cfg, ctx, _, select, notify, worker = saved_reply
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    assert win.isVisible() and win.presentation_mode == "manual" and win._input.toPlainText() == "A reply"
    win._input.setPlainText("A edited after promotion")
    select("B")
    if notify_first:
        notify()
        assert not win._input.toPlainText()
    win.send_message()
    if not notify_first:
        notify()
    assert not win._input.toPlainText() and win._db.get_last_conversation(ctx["character"], "B") is None
    worker.assert_not_called()
    assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier", "only A"]
    select(ctx["user_key"])
    notify()
    assert win._input.toPlainText() == "A edited after promotion"
    win.send_message()
    worker.return_value.start.assert_called_once()
    assert win._db.get_messages(ctx["conv_id"], limit=1)[0]["content"] == "A edited after promotion"
    assert cfg.get("fps") == 59
    win._worker = None


@pytest.mark.parametrize("unavailable", [None, "missing", "corrupt", "database"])
def test_hover_uses_committed_user_before_settings_notification(saved_reply, monkeypatch, unavailable):
    import sqlite3
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, path, select, notify, worker = saved_reply
    QTest.keyClick(win._input, Qt.Key.Key_Escape)
    cfg.set("compact_ai_window_enabled", True)
    win.apply_compact_setting(True)
    assert not win.isVisible() and not win._input.toPlainText()
    geometry, flags = win.geometry(), win.windowFlags()
    select("B")
    assert cfg.get("active_user_profile") == ctx["user_key"]
    committed = path.read_bytes()
    if unavailable == "missing":
        path.unlink()
    elif unavailable == "corrupt":
        path.write_bytes(b"{")
    with monkeypatch.context() as patch:
        if unavailable == "database":
            patch.setattr(win._db, "get_last_conversation", Mock(side_effect=sqlite3.OperationalError("busy")))
        win.set_pet_hovered(True)
        win._hover_reveal_timer.timeout.emit()
        assert win.isVisible() and win._input_shell.isVisible() and not win._input.toPlainText()
        win.send_message()
    worker.assert_not_called()
    assert win.geometry() == geometry and win.windowFlags() == flags
    assert cfg.get("fps") == 59 and cfg.get("active_user_profile") == ctx["user_key"]
    if unavailable in ("missing", "corrupt"):
        assert not path.exists() if unavailable == "missing" else path.read_bytes() == b"{"
        path.write_bytes(committed)
    notify()
    assert not win._input.toPlainText()
    select(ctx["user_key"])
    notify()
    assert win._input.toPlainText() == "A reply"
    assert not win._db.get_last_conversation(ctx["character"], "B")
    # Losing authority after restoration must also stop a send, not recover using defaults.
    current = path.read_bytes()
    path.unlink()
    win.send_message()
    worker.assert_not_called()
    assert not win._input.toPlainText() and not path.exists()
    path.write_bytes(current)
    win.hide()
    win.reveal()
    assert win._input.toPlainText() == "A reply" and cfg.get("fps") == 59


@pytest.mark.parametrize("late_change", ["user", "conversation"])
def test_auto_hidden_reopen_checks_draft_at_hover_and_again_at_send(bubble, services, monkeypatch, late_change):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, cfg, ctx, _ = bubble
    service, _, _ = services
    service.cfg = cfg
    service._overlays[win._character] = win
    worker = Mock()
    worker.return_value.isRunning.return_value = False
    monkeypatch.setattr(compact_module, "LLMStreamWorker", worker)
    monkeypatch.setattr(win, "_handle_local_memory_command", lambda _: False)
    monkeypatch.setattr(compact_module, "build_system_prompt", lambda *_: "system")
    monkeypatch.setattr(compact_module, "build_relationship_context", lambda *_: "")

    def settings(key, value):
        cfg.set(key, value)
        service.handle_line("SETTINGS\t" + json.dumps({key: value}))

    def hover():
        win.set_pet_hovered(True)
        win._hover_reveal_timer.timeout.emit()
        assert win.isVisible() and win._input_shell.isVisible()

    assert win.present_screen(ctx, "A context", lambda: None) == "presented"
    win._open_bubble_reply()
    win._input.setPlainText("A private")
    settings("compact_ai_window_enabled", True)
    settings("compact_ai_window_enabled", False)
    QTest.keyClick(win._input, Qt.Key.Key_Escape)
    settings("compact_ai_window_enabled", True)  # Auto-hide stays on.
    assert not win.isVisible() and not win._input.toPlainText()
    settings("user_name", "B")
    hover()
    assert not win._input.toPlainText()
    win.send_message()
    worker.assert_not_called()
    win.hide()
    settings("user_name", ctx["user_key"])
    hover()
    assert win._input.toPlainText() == "A private"
    win._input.insertPlainText(" edited ")
    text = win._input.toPlainText()

    if late_change == "user":
        cfg.set("user_name", "B")  # Send before the settings notification.
    else:
        other = win._db.create_conversation(ctx["character"], "new context", ctx["user_key"])
        win._db.add_message(other, "user", "unrelated")
    win.send_message()
    worker.assert_not_called()
    assert not win._input.toPlainText() and win._db.get_last_conversation(ctx["character"], "B") is None
    assert [m["content"] for m in win._db.get_messages(ctx["conv_id"])] == ["earlier", "A context"]
    if late_change == "conversation":
        assert [m["content"] for m in win._db.get_messages(other)] == ["unrelated"]
        win._db.delete_conversation(other)
    win.hide()
    settings("user_name", ctx["user_key"])
    hover()
    assert win._input.toPlainText() == text
    win.send_message()
    worker.return_value.start.assert_called_once()
    assert win._db.get_messages(ctx["conv_id"], limit=1)[0]["content"] == text.strip()
    win._worker = None


def test_visible_manual_window_keeps_composer_after_proactive_ttl(bubble):
    win, cfg, ctx, _ = bubble
    cfg.set("compact_ai_window_enabled", True)
    win.reveal()
    win._input.clearFocus()
    assert win.present_screen(ctx, "in manual", lambda: None) == "presented"
    old = win._bubble_token, win._bubble_timer_generation
    win._set_output_text("new response")
    win._expire_bubble(*old)
    assert win.presentation_mode == "manual" and win.isVisible()
    assert win._input_shell.isVisible() and win._output.toPlainText() == "new response"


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
    llm = Mock(); monkeypatch.setattr(compact_module, "LLMStreamWorker", llm)
    llm.return_value.isRunning.return_value = False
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
    worker = Mock()
    worker.return_value.isRunning.return_value = False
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
