"""Computer Use orchestration only. No real desktop or input device."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bandori_core import _pet_screen as native
from bandori_tools import computer_tools as tools


@pytest.fixture
def device(monkeypatch):
    cfg = dict(computer_use_enabled=True, computer_use_allow_mouse=True, computer_use_send_screenshots=False)
    state = SimpleNamespace(origin=-3, config=cfg, move=Mock(), allowed=True, error=None, grabs=0)

    def grab(limit):
        state.grabs += 1
        if state.error:
            raise state.error
        return native._from_rgb(3, 3, bytes(27), (state.origin, -2, 6, 8), limit)

    def resolve(x, y, shot):
        if shot is None:
            raise AssertionError("must not reinterpret stale coordinates")
        if shot.desktop[0] != state.origin:
            raise RuntimeError
        return shot.map(x, y)

    monkeypatch.setattr(native, "grab", grab)
    monkeypatch.setattr(native, "resolve_point", resolve)
    monkeypatch.setattr(tools, "check_capture_safety", lambda: SimpleNamespace(allowed=state.allowed))
    monkeypatch.setattr(tools, "_mouse_move", state.move)
    return state


def capture(config):
    return tools.run_computer_tool("computer_screenshot", {}, config)


def move(config, x=1, y=1):
    return tools.run_computer_tool("computer_move", {"x": x, "y": y}, config)


def test_isolated_sessions_and_invalidated_geometry(device):
    a = device.config
    b = dict(a)
    first = capture(a)
    assert set(first) == {"content", "extra_messages"}
    assert "3x3" in first["content"] and "6x8" in first["content"]
    assert first["extra_messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    device.origin = 5
    capture(b)
    assert "changed" in move(a)["content"]
    move(b)
    device.move.assert_called_once_with(7, 2)
    device.origin = -3
    assert "new screenshot" in move(a)["content"]
    capture(a)
    move(a)
    device.move.assert_called_with(-1, 2)
    assert device.move.call_count == 2
    assert device.grabs == 3


@pytest.mark.parametrize("x", [-1, 3, 2**80, None, float("inf"), float("nan"), "1", 1.5, True])
def test_bad_input_never_targets_arbitrary_desktop_pixel(device, x):
    capture(device.config)
    assert "failed" in move(device.config, x)["content"]
    device.move.assert_not_called()


def test_revoked_safety_and_failed_refresh_never_reuse_pixels(device):
    cfg = device.config
    capture(cfg)
    device.allowed = False
    assert not capture(cfg)["extra_messages"]
    assert device.grabs == 1
    device.allowed = True
    device.error = PermissionError("private OS details")
    failed = capture(cfg)
    assert "private" not in failed["content"] and not failed["extra_messages"]
    assert device.grabs == 2
    assert "new screenshot" in move(cfg)["content"]
    device.move.assert_not_called()


@pytest.mark.parametrize("allowed", [False, True])
def test_screenshot_switches_and_no_auxiliary_rerouting(device, monkeypatch, allowed):
    cfg = device.config
    cfg.update(computer_use_allow_screenshot=allowed, llm_aux_vision_fallback_enabled=True, llm_aux_model_id="aux")
    aux = Mock(return_value="")
    monkeypatch.setattr(tools, "analyze_images_with_aux_model", aux)
    result = capture(cfg)
    assert not result["extra_messages"]
    assert device.grabs == int(allowed)
    assert aux.call_count == int(allowed)
    aux.side_effect = RuntimeError("private provider response")
    assert "private" not in capture(cfg)["content"]


def test_auto_screenshot_revoked_during_safety_probe(device, monkeypatch):
    cfg = device.config
    cfg.update(computer_use_send_screenshots=True, computer_use_allow_wait=True)

    def revoke():
        cfg["computer_use_send_screenshots"] = False
        return SimpleNamespace(allowed=True)

    monkeypatch.setattr(tools, "check_capture_safety", revoke)
    monkeypatch.setattr(tools.time, "sleep", lambda _: None)
    result = tools.run_computer_tool("computer_wait", {"seconds": 1}, cfg)
    assert not result["extra_messages"]
    assert device.grabs == 0
