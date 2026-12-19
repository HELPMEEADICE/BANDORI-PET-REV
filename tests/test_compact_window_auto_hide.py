"""Check the controller's compact chat routing with a simulated Rust child."""
import os
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from bandori_core.native_chat import Child
from bandori_core.settings_owner import apply_owner_settings
from bandori_ui.native_pet_services import NativePetServices


@pytest.fixture
def services(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *args: None)
    monkeypatch.setattr(Child, "start", lambda self, args: None)
    frames = []

    def post(child, **frame):
        frames.append(frame)
        return True

    monkeypatch.setattr(Child, "post", post)
    cfg = {
        "models": [{"character": "kasumi", "costume": "live_default", "pet_mode": "live2d"}],
        "compact_ai_window_enabled": True,
        "compact_ai_window_auto_hide": True,
    }
    service = NativePetServices(app, cfg, Mock(), Mock(), Mock(), Mock(shutting_down=False))
    service.configure_models(cfg["models"])
    yield service, cfg, frames
    service.close()
    service.deleteLater()


def _native_event(kind, data=None):
    return {"character": "kasumi", "costume": "live_default", "event": kind, "data": data or {}}


@pytest.mark.parametrize(("value", "expected"), [(0, 1), (10000, 600), ("bad", 8), (float("inf"), 8)])
def test_owner_clamps_auto_hide_seconds_before_broadcast(value, expected):
    cfg = Mock()
    cfg.save.return_value = True
    patch = {"compact_ai_window_auto_hide_seconds": value}
    assert apply_owner_settings(cfg, patch, {}, active=lambda: False, relaunch=None)
    assert patch == {"compact_ai_window_auto_hide_seconds": expected}
    cfg.save.assert_called_once_with(patch=patch)


def test_ready_does_not_launch_an_auto_hidden_overlay(services):
    service, _, frames = services
    service.handle_event(_native_event("ready"))
    assert service.rust_chat.compact is None and not frames


def test_ready_shows_overlay_when_auto_hide_is_off(services):
    service, cfg, frames = services
    cfg["compact_ai_window_auto_hide"] = False
    service.handle_event(_native_event("ready"))
    assert [f["command"] for f in frames] == ["open", "show"]


def test_hover_event_reaches_the_overlay(services):
    service, cfg, frames = services
    service.handle_event(_native_event("hover", {"inside": True}))
    assert frames[-1] == {
        "kind": "compact", "character": "kasumi", "command": "hover",
        "data": {"inside": True, "reveal": True},
    }
    cfg["compact_ai_window_auto_hide"] = False
    service.handle_event(_native_event("hover", {"inside": False}))
    assert frames[-1]["command"] == "hover"
    assert frames[-1]["data"] == {"inside": False, "reveal": False}


@pytest.mark.parametrize("setting", ["compact_ai_window_show_on_hover", "compact_ai_window_auto_hide",
                                     "compact_ai_window_enabled"])
def test_hover_respects_visibility_settings(services, setting):
    service, cfg, frames = services
    cfg[setting] = False
    service.handle_event(_native_event("hover", {"inside": True}))
    assert service.rust_chat.compact is None and not frames


def test_ai_event_reveals_the_overlay(services):
    service, _, frames = services
    service.handle_line('AI_EVENT\t{"state":"thinking","text":"hi"}')
    assert [f["command"] for f in frames] == ["open", "show", "event"]
    assert frames[-1]["data"] == {"state": "thinking", "text": "hi"}


def test_settings_preserve_auto_hidden_overlay_until_auto_hide_is_disabled(services):
    service, cfg, frames = services
    service.handle_event(_native_event("hover", {"inside": True}))
    frames.clear()
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":true}')
    assert not frames
    cfg["compact_ai_window_auto_hide"] = False
    service.handle_line('SETTINGS\t["compact_ai_window_auto_hide"]')
    assert [f["command"] for f in frames] == ["show"]


def test_invalid_settings_do_not_refresh_chat_or_change_visibility(services):
    service, _, frames = services
    service.rust_chat.chat = Mock()
    service.handle_line('SETTINGS\t{')
    service.rust_chat.chat.gateway.sync_settings.assert_not_called()
    assert not frames
    service.handle_line('SETTINGS\t{"llm_web_search_enabled":true}')
    service.rust_chat.chat.gateway.sync_settings.assert_called_once_with()


def test_pet_motion_and_position_reset_forward_current_pet_bounds(services):
    service, _, frames = services
    service.handle_event(_native_event("hover", {"inside": True}))
    frames.clear()
    service.handle_line('PEER_POS\t{"character":"kasumi","x":400,"y":500,"w":300,"h":400}')
    service.handle_line('SETTINGS\t{"compact_ai_window_reset_position":true}')
    assert [f["command"] for f in frames] == ["position", "reset_position", "position"]
    for frame in frames[::2]:
        assert tuple(frame["data"][key] for key in "xywh") == (400, 500, 300, 400)
