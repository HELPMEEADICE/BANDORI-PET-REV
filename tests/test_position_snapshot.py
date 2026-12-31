"""Observe live Rust snapshots at the compact and desktop process boundaries."""
import json

import pytest

from tests.native_runtime import running


def position(h, pid, x, **extra):
    frame = dict(character="anon", instance=h.start(pid)["id"], x=x, y=30, w=240, h=360)
    return dict(op="lossy", line="PEER_POS\t" + json.dumps({**frame, **extra}))


def rect(frame):
    return tuple(frame["data"][key] for key in "xywh")


def show(h):
    h.call("config.patch", changes={"compact_ai_window_enabled": True, "compact_ai_window_auto_hide": False})
    return h.child("compact")


def start_unready(h):
    pid = h.child("pet", ready=False)
    h.wait_line(pid, "attached", "pet")
    return pid


def snapshot(h, x):
    return h.until(lambda s: (s["pets"][0]["position"] or {}).get("x") == x)["pets"][0]


def test_only_first_position_changes_readiness_and_initializes_overlay(tmp_path):
    with running(tmp_path, plans=("pet.unready",)) as h:
        pid = start_unready(h)
        compact = show(h)
        assert rect(h.compact_wait(compact, "open")) == (100, 100, 400, 0)
        h.write(pid, position(h, pid, 0))
        assert rect(h.compact_wait(compact, "position")) == (0, 30, 240, 360)
        for start in range(1, 100, 20):
            h.write(pid, *(position(h, pid, x) for x in range(start, start + 20)))
            snapshot(h, start + 19)
        h.write(pid, position(h, pid, 120))
        assert snapshot(h, 120)["instance"] == h.start(pid)["id"]
        rejected = h.call("diagnostics.ipc")["rejected"]
        h.write(pid, position(h, pid, 80, instance="obsolete"))
        h.until(lambda _: h.call("diagnostics.ipc")["rejected"] > rejected)
        h.call("chat.open", character="anon")
        args = h.start(h.child("chat"))["args"]
        assert [int(args[args.index("--pet-" + k) + 1]) for k in "xywh"] == [120, 30, 240, 360]
        assert len(h.compact_frames(compact, "position")) == 1


def test_position_overtaking_ready_rebinds_existing_compact_snapshot(tmp_path):
    with running(tmp_path, plans=("pet.unready",)) as h:
        pid = start_unready(h)
        compact = show(h)
        first = h.compact_wait(compact, "open")
        h.write(pid, position(h, pid, 280))
        assert not snapshot(h, 280)["visible"]
        current = h.compact_wait(compact, "position")
        assert rect(current) == (280, 30, 240, 360)
        assert current["data"]["instance"] == first["data"]["instance"] == h.start(pid)["id"]
        h.write(pid, h.event(pid, "ready", {"pet_mode": "live2d"}))
        assert h.child("pet") == pid
        assert not h.status()["pets"][0]["visible"]
        h.write(pid, h.event(pid, "presentation", {"visible": True}))
        assert h.pet() == pid
        assert len(h.compact_frames(compact, "open")) == len(h.compact_frames(compact, "position")) == 1


@pytest.mark.parametrize("value", ["null", "{}", "invalid", {"instance": "old"}, {"character": "rana"}])
def test_snapshot_cannot_replace_a_different_instance(tmp_path, value):
    with running(tmp_path, plans=("pet.unready",)) as h:
        pid = start_unready(h)
        bad = position(h, pid, 5, **value) if isinstance(value, dict) else dict(op="lossy", line="PEER_POS\t" + value)
        rejected = h.call("diagnostics.ipc")["rejected"]
        h.write(pid, bad)
        h.until(lambda _: h.call("diagnostics.ipc")["rejected"] > rejected)
        assert not h.status()["pets"][0]["position"]
        h.call("chat.open", character="anon")
        args = h.start(h.child("chat"))["args"]
        assert [int(args[args.index("--pet-" + k) + 1]) for k in "xywh"] == [100, 100, 400, 500]


@pytest.mark.parametrize(("x", "extra", "expected"), [
    (40, dict(output_origin=[0], scale=1.5), (40, 30, 240, 360)),
    (40, dict(output_origin=["bad", 0], scale=2), (40, 30, 240, 360)),
    (2**48, {}, (1_000_000, 30, 240, 360)),
    (40, dict(w=None), (100, 100, 400, 0)),
    ({"invalid": 30}, {}, (100, 100, 400, 0)),
])
def test_invalid_snapshot_fields_cannot_abort_binding(tmp_path, x, extra, expected):
    with running(tmp_path, plans=("pet.unready",)) as h:
        pid = start_unready(h)
        h.write(pid, position(h, pid, x, **extra))
        snapshot(h, x)
        compact = show(h)
        assert rect(h.compact_wait(compact, "open")) == expected
        if extra.get("w", 1) is None:
            h.write(pid, position(h, pid, 150))
            assert rect(h.compact_wait(compact, "position")) == (150, 30, 240, 360)


def test_private_open_and_screen_change_keep_logical_geometry(tmp_path):
    with running(tmp_path, options=("--settings",)) as h:
        pid = h.pet()
        h.write(pid, position(h, pid, -2360, output_origin=[-2560, 0], scale=2))
        snapshot(h, -2360)
        compact = show(h)
        frame = h.compact_wait(compact, "open")
        assert rect(frame) == (-2460, 15, 120, 180)
        assert frame["data"]["screens"] == h.call("platform.displays")["screens"]
        h.write(pid, position(h, pid, 60, wayland_scale=1.5))
        snapshot(h, 60)
        assert h.applied(h.child("settings"), {"compact_ai_window_reset_position": True})["accepted"]
        assert rect(h.compact_wait(compact, "position")) == (40, 20, 160, 240)
        assert len(h.compact_frames(compact, "position")) == 1


def test_streaming_overlay_events_do_not_refresh_positions(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=True, ai_event_overlay_enabled=True)
    with running(tmp_path, config=config) as h:
        pid = h.pet()
        frame = 'AI_EVENT\t{"character":"anon","state":"stream","text":"."}'
        for i in range(5):
            h.write(pid, *([frame] * 16))
            compact = h.child("compact")
            h.compact_wait(compact, "event", (i + 1) * 16)
        assert len(h.compact_frames(compact, "open")) == 1 and not h.compact_frames(compact, "position")
        assert len(h.compact_frames(compact, "event")) == 80
        h.write(pid, dict(op="crash"))
        new_pid = h.child("pet", different=pid)
        assert h.pet() == new_pid
        h.write(new_pid, frame)
        next_compact = h.child("compact", different=compact)
        assert h.compact_wait(next_compact, "open")["data"]["instance"] == h.start(new_pid)["id"]
        assert h.call("diagnostics.ipc")["dropped_reliable"] == 0
