"""Test compact visibility through the Rust owner and real process pipes."""
import json

import pytest

from tests.native_runtime import running


@pytest.fixture
def services(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=True, ai_event_overlay_enabled=True)
    with running(tmp_path, config=config, options=("--settings",)) as host:
        yield host, host.pet(), host.child("settings")


def hover(h, pet, inside):
    h.write(pet, h.event(pet, "hover", {"inside": inside}))


@pytest.mark.parametrize(("value", "expected"), [(0, 1), (10000, 600), ("bad", 8), ("inf", 8)])
def test_owner_clamps_auto_hide_seconds_before_broadcast(tmp_path, value, expected):
    key = "compact_ai_window_auto_hide_seconds"
    with running(tmp_path, config={key: 17}) as h:
        pet = h.pet()
        h.call("config.patch", changes={key: value})
        frame = h.wait_line(pet, "control", "SETTINGS\t")
        assert json.loads(frame.split("\t", 1)[1]) == {key: expected}
        assert h.saved()[key] == expected


def test_nonfinite_json_is_rejected_without_saving(services):
    h, _, ui = services
    initial = h.saved()
    rejected = h.managed(ui, "SETTINGS", json.dumps(dict(compact_ai_window_auto_hide_seconds=float("inf"))))
    assert "error" in rejected and h.saved() == initial


def test_ready_does_not_launch_an_auto_hidden_overlay(services):
    h, _, _ = services
    assert all(c["kind"] != "compact" for c in h.status()["children"])


def test_ready_shows_overlay_when_auto_hide_is_off(tmp_path):
    with running(tmp_path, config=dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=False)) as h:
        pet = h.pet()
        compact = h.child("compact")
        h.compact_wait(compact, "show")
        frames = h.compact_frames(compact)
        assert [f["command"] for f in frames if f["command"] != "position"] == ["open", "show"]
        assert frames[0]["data"]["instance"] == h.start(pet)["id"]


def test_hover_event_reaches_the_overlay(services):
    h, pet, ui = services
    hover(h, pet, True)
    compact = h.child("compact")
    assert h.compact_wait(compact, "hover") == {
        "kind": "compact", "character": "anon", "command": "hover",
        "data": {"inside": True, "reveal": True},
    }
    assert h.applied(ui, dict(compact_ai_window_auto_hide=False))["accepted"]
    hover(h, pet, False)
    assert h.compact_wait(compact, "hover", 2)["data"] == {"inside": False, "reveal": False}


@pytest.mark.parametrize("setting", ["compact_ai_window_show_on_hover", "compact_ai_window_auto_hide",
                                     "compact_ai_window_enabled"])
def test_hover_respects_visibility_settings(services, setting):
    h, pet, ui = services
    assert h.applied(ui, {setting: False})["accepted"]
    hover(h, pet, True)
    h.write(pet, h.event(pet, "presentation", dict(visible=True, pressed=True)))
    state = h.until(lambda s: s["pets"][0]["pressed"])
    if setting == "compact_ai_window_auto_hide":
        # Making an existing overlay permanent requests "show" once. Hover
        # must no longer reveal it or cause another launch.
        compact = h.child("compact")
        assert h.compact_wait(compact, "hover")["data"] == {"inside": True, "reveal": False}
        assert len(h.compact_frames(compact, "show")) == 1
    else:
        assert all(c["kind"] != "compact" for c in state["children"])


def test_ai_event_reveals_the_overlay(services):
    h, pet, _ = services
    h.write(pet, 'AI_EVENT\t{"state":"thinking","text":"hi"}')
    compact = h.child("compact")
    assert h.compact_wait(compact, "event")["data"] == {"state": "thinking", "text": "hi"}
    assert [f["command"] for f in h.compact_frames(compact)] == ["open", "show", "event"]


def test_settings_preserve_auto_hidden_overlay_until_auto_hide_is_disabled(services):
    h, pet, ui = services
    hover(h, pet, True)
    compact = h.child("compact")
    h.compact_wait(compact, "hover")
    assert h.applied(ui, dict(compact_ai_window_enabled=True))["accepted"]
    assert not h.compact_frames(compact, "show")
    assert h.applied(ui, dict(compact_ai_window_auto_hide=False))["accepted"]
    h.compact_wait(compact, "show")
    assert len(h.compact_frames(compact, "show")) == 1


def test_invalid_settings_do_not_refresh_chat_or_change_visibility(services):
    h, pet, ui = services
    h.call("chat.open", character="anon")
    chat = h.child("chat")
    h.call("runtime.subscribe", topics=["configuration.changed"])
    assert "error" in h.managed(ui, "SETTINGS", "{")
    assert h.status()["compact"] == {} and not h.events
    assert not h.recorded(pet, "control", "SETTINGS\t")
    assert h.applied(ui, {"llm_web_search_enabled": True})["accepted"]
    assert len(h.events) == 1 and h.events[0]["event"] == "configuration.changed"
    assert h.child("chat") == chat
    assert "llm_web_search_enabled" in h.wait_line(pet, "control", "SETTINGS\t")


def test_pet_motion_and_position_reset_forward_current_pet_bounds(services):
    h, pet, ui = services
    hover(h, pet, True)
    compact = h.child("compact")
    h.compact_wait(compact, "hover")
    pos = dict(character="anon", instance=h.start(pet)["id"], x=400, y=500, w=300, h=400)
    h.write(pet, dict(op="lossy", line="PEER_POS\t" + json.dumps(pos)))
    h.until(lambda s: s["pets"][0]["position"]["x"] == 400)
    assert h.applied(ui, {"compact_ai_window_reset_position": True})["accepted"]
    frame = h.compact_wait(compact, "position")
    assert [f["command"] for f in h.compact_frames(compact)][-2:] == ["reset_position", "position"]
    assert tuple(frame["data"][key] for key in "xywh") == (400, 500, 300, 400)
    assert "compact_ai_window_reset_position" not in h.saved()
