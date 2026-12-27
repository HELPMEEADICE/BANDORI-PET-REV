"""The UI reads positions at business boundaries. Compact follows pets in Rust."""

import json
import os
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QObject
from PySide6.QtWidgets import QApplication

from bandori_core.native_chat import CompactProxy
from bandori_core.owned_processes import OwnedProcesses
from bandori_ui.native_pet_services import NativePetServices


@pytest.fixture
def service(monkeypatch):
    if not os.getenv("QT_QPA_PLATFORM"):
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *_: None)
    lookup = Mock(return_value=None)
    ui = NativePetServices(app, {}, Mock(), Mock(), Mock(), OwnedProcesses(), position_lookup=lookup)
    ui.roles["a"] = dict(character="a", instance="new", position={}, visible=True)
    yield ui, lookup
    ui._overlays.clear()
    ui.close()
    ui.deleteLater()


def position(x, **extra):
    return json.dumps({**dict(character="a", instance="new", x=x, y=30, w=240, h=360), **extra})


def test_only_first_position_changes_readiness_and_initializes_overlay(service):
    ui, lookup = service
    overlay = ui._overlays["a"] = Mock()
    changed = Mock()
    ui.screen_conditions_changed.connect(changed)
    for x in range(100):
        lookup.return_value = position(x)
        ui.handle_line("PEER_POS\t" + lookup.return_value)
    assert ui.screen_instance("a") == "new"
    changed.assert_called_once_with()
    lookup.assert_called_once_with("new")
    overlay.position.assert_called_once()
    lookup.return_value = position(120)
    assert ui._pet_info("a")["position"]["x"] == 120
    assert ui._chat_context("a")["pet"] == [120, 30, 240, 360]
    assert ui.roles["a"]["position"]["x"] == 99
    ui.handle_line("PEER_POS\t" + position(80, instance="old"))
    assert ui.screen_instance("a") == "new"
    changed.assert_called_once_with()


def test_position_overtaking_ready_rebinds_existing_compact_snapshot(service):
    ui, lookup = service
    ui.roles["a"].update(instance="old", position={})
    overlay = ui._overlays["a"] = Mock(instance="old")
    lookup.return_value = position(280)
    ui.handle_line("PEER_POS\t" + lookup.return_value)
    assert not ui.roles["a"]["position"]
    ui.handle_event(dict(character="a", instance="new", event="ready"))
    assert not ui.screen_instance("a")
    ui.handle_event(dict(character="a", instance="new", event="presentation", data={"visible": True}))
    assert ui.screen_instance("a") == "new"
    lookup.assert_called_once_with("new")
    overlay.invalidate_screen_history.assert_called_once_with()
    overlay.position.assert_called_once()
    assert overlay.position.call_args.args == (280, 30, 240, 360)


@pytest.mark.parametrize("value", [None, "{}", "invalid", position(5, instance="old"), position(5, character="b")])
def test_snapshot_cannot_replace_a_different_instance(service, value):
    ui, lookup = service
    lookup.return_value = value
    assert not ui._pet_info("a")["position"]
    assert ui._chat_context("a")["pet"] == [100, 100, 400, 500]
    assert ui._pet_info("missing") == {}


@pytest.mark.parametrize(("raw", "expected"), [
    (position(40, output_origin=[0], scale=1.5), (40, 30, 240, 360)),
    (position(40, output_origin=["bad", 0], scale=2), (40, 30, 240, 360)),
    (position(2**48), (1_000_000, 30, 240, 360)),
    (position(40, w=None), (100, 100, 400, 0)),
    (position({"invalid": 30}), (100, 100, 400, 0)),
])
def test_invalid_snapshot_fields_cannot_abort_binding(service, raw, expected):
    ui, lookup = service
    lookup.return_value = raw
    overlay = ui._overlays["a"] = Mock()
    ui.handle_line("PEER_POS\t" + raw)
    assert overlay.position.call_args.args == expected
    if json.loads(raw)["w"] is None:
        assert ui.screen_instance("a") is None


def test_private_open_and_screen_change_keep_logical_geometry(service):
    ui, lookup = service
    QCoreApplication.processEvents()
    child = QObject(ui)
    child.runtime = ui.rust_chat
    child.post = Mock(return_value=True)
    overlay = ui._overlays["a"] = CompactProxy(child, "a")
    lookup.return_value = position(-2360, output_origin=[-2560, 0], scale=2)
    ui._position_overlay("a", overlay)
    frame = child.post.call_args.kwargs
    assert frame["command"] == "open"
    data = frame["data"]
    assert [data[k] for k in ("x", "y", "w", "h")] == [-2460, 15, 120, 180]
    primary = QApplication.primaryScreen()
    assert data["screens"][0] == dict(geometry=primary.geometry().getRect(),
                                       bounds=primary.availableGeometry().getRect(),
                                       scale=primary.devicePixelRatio())
    lookup.return_value = position(60, wayland_scale=1.5)
    for _ in range(8):
        ui.rust_radial._schedule_relayout()
    QCoreApplication.processEvents()
    assert child.post.call_count == 2
    frame = child.post.call_args.kwargs
    assert frame["command"] == "position"
    assert [frame["data"][k] for k in ("x", "y", "w", "h")] == [40, 20, 160, 240]


def test_streaming_overlay_events_do_not_refresh_positions(service):
    ui, lookup = service
    QCoreApplication.processEvents()
    lookup.return_value = position(300)
    child = QObject(ui)
    child.runtime = ui.rust_chat
    child.post = Mock(return_value=True)
    ui.cfg["compact_ai_window_enabled"] = True
    ui.rust_chat.overlay = Mock(return_value=CompactProxy(child, "a"))
    for _ in range(80):
        ui.handle_line('AI_EVENT\t{"character":"a","state":"stream","text":"."}')
    lookup.assert_called_once_with("new")
    commands = [call.kwargs["command"] for call in child.post.call_args_list]
    assert commands.count("open") == 1 and "position" not in commands
    assert commands.count("event") == 80
    ui.roles["a"]["instance"] = "replacement"
    lookup.return_value = position(250, instance="replacement")
    ui._ensure_overlay("a")
    assert child.post.call_args.kwargs["command"] == "open"
    assert child.post.call_args.kwargs["data"]["instance"] == "replacement"
