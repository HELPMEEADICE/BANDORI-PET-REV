"""End-to-end pet controls using a Rust owner and native IPC test peers."""

import json
import os
from pathlib import Path
import time

import psutil
import pytest

from tests.native_runtime import running


MODEL = dict(character="anon", costume="live_default", default_motion="idle", pet_mode="live2d")


def placement(h, pid, **data):
    h.write(pid, h.event(pid, "placement", data), h.event(pid, "presentation", dict(visible=True, pressed=True)))
    h.until(lambda s: s["pets"][0]["pressed"])


def payload(line):
    return json.loads(line.split("\t", 1)[1])


def show_menu(h, pet, count=1, **data):
    h.write(pet, h.event(pet, "context_menu", data))
    menu = h.child("radial")
    opened = payload(h.wait_line(menu, "commands", "SHOW\t", count))
    return menu, opened


def menu_frames(opened, action):
    args = {key: opened[key] for key in ("version", "character_id", "request_id")}
    return ["STATE\t" + json.dumps(dict(args, state="OPEN")), "ACT\t" + json.dumps(dict(args, action=action))]


@pytest.mark.parametrize("shutdown", [False, True], ids=["live", "during-shutdown"])
def test_busy_config_preserves_the_latest_coordinates_of_both_modes_and_roles(tmp_path, shutdown):
    from bandori_core.config_manager import _config_file_lock

    with running(tmp_path, roles=("anon", "rana")) as h:
        first, second = h.pet(), h.pet("rana")
        file = tmp_path / "config.json"
        with _config_file_lock(file):
            h.write(first, h.event(first, "placement", dict(x=-21, pet_mode="pixel")),
                    h.event(first, "placement", dict(x=-20, pet_mode="pixel")),
                    h.event(first, "placement", dict(x=55, pet_mode="live2d")),
                    h.event(first, "presentation", dict(visible=True, pressed=True)))
            h.write(second, h.event(second, "placement", dict(x=500, y=202, pet_mode="live2d")),
                    h.event(second, "presentation", dict(visible=True, pressed=True)))
            h.until(lambda s: len(s["pets"]) == 2 and all(p["pressed"] for p in s["pets"]))
            before = h.saved()
            assert all("window_x" not in entry for entry in before["models"])
            before["language"] = "ja"
            before["models"][1]["default_motion"] = "awake"
            file.write_text(json.dumps(before), encoding="utf-8")
            if shutdown:
                assert h.call("runtime.shutdown")
                # The children can finish before the editor relinquishes its
                # lock. The owner is responsible for completing the writes.
                assert not psutil.wait_procs(list(h.children.values()), timeout=1)[1]
                assert h.proc.poll() is None
        if shutdown:
            assert h.proc.wait(5) == 0
        else:
            h.until(lambda _: all("window_x" in model for model in h.saved()["models"])
                    and h.saved()["models"][0].get("pixel_window_x") == -20)
            assert h.pet() == first and h.pet("rana") == second
        saved = h.saved()
        assert saved["language"] == "ja"
        assert saved["models"][0]["pixel_window_x"] == -20
        assert saved["models"][0]["window_x"] == 55
        assert saved["models"][1]["window_x"] == 500
        assert saved["models"][1]["window_y"] == 202
        assert saved["models"][1]["default_motion"] == "awake"
        assert not any("business event rejected" in message or "unable to save pet position" in message
                       for message in h.errors)


def test_native_placement_updates_only_the_target_models_geometry(tmp_path):
    second = dict(MODEL, character="rana")
    with running(tmp_path, config=dict(models=[MODEL, second], secret_key="preserve")) as h:
        pet = h.pet()
        before = h.status()["revision"]
        placement(h, pet, x=-120, y=90, width=400, height=650)
        saved = h.saved()
        assert saved["models"][0]["window_x"] == -120
        assert saved["models"][0]["default_motion"] == "idle"
        assert saved["models"][1] == second and saved["secret_key"] == "preserve"
        assert h.status()["revision"] == before + 1 and h.pet() == pet


def test_display_reset_centers_native_pets_and_handles_missing_geometry(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), options=("--settings",)) as h:
        pets = [h.pet(name) for name in ("anon", "rana")]
        screens = h.call("platform.displays")["screens"]
        assert h.applied(h.child("settings"), dict(reset_pet_positions=True))["accepted"]
        commands = [payload(h.wait_line(pets[0], "control", "NATIVE_CONTROL\t", i + 1)) for i in range(2)]
        assert [m["character"] for m in commands] == ["anon", "rana"]
        if screens:
            screen = screens[0]
            x, y, w, height = screen["available"]
            scale = screen["scale"]
            dx, dy = max(0, round(w * scale) - 120), max(0, round(height * scale) - 180)
            for cmd, offset in zip(commands, [-24, 24]):
                assert cmd["command"] == "position"
                assert cmd["x"] == round(x * scale) + max(0, min(dx, dx // 2 + round(offset * scale)))
                assert cmd["y"] == round(y * scale) + dy // 2
        else:
            assert all(c["command"] == "reset" for c in commands)
        assert "reset_pet_positions" not in h.saved()
    with running(tmp_path / "no geometry", plans=("pet.unready",), options=("--settings",)) as h:
        pet = h.child("pet", ready=False)
        h.wait_line(pet, "attached", "pet")
        assert h.applied(h.child("settings"), dict(reset_pet_positions=True))["accepted"]
        assert payload(h.wait_line(pet, "control", "NATIVE_CONTROL\t"))["command"] == "reset"


def test_unknown_or_stale_costume_cannot_overwrite_saved_geometry(tmp_path):
    with running(tmp_path) as h:
        pid = h.pet()
        original = h.saved()
        h.write(pid, h.event(pid, "placement", {"x": 200}, costume="old"),
                h.event(pid, "placement", {"x": 500}, character="unknown"),
                h.event(pid, "presentation", dict(visible=True, pressed=True)))
        h.until(lambda s: s["pets"][0]["pressed"])
        assert h.saved() == original


def test_pixel_position_uses_its_own_saved_coordinates(tmp_path):
    with running(tmp_path, config=dict(models=[dict(MODEL, pet_mode="pixel", window_x=800)])) as h:
        placement(h, h.pet(), x=100, y=200)
        model = h.saved()["models"][0]
        assert model["pixel_window_x"] == 100
        assert model["window_x"] == 800


def test_single_role_without_models_keeps_pixel_placement_on_toggle(tmp_path):
    with running(tmp_path, config=dict(models=[], pet_mode="pixel", window_x=20)) as h:
        pet = h.pet()
        placement(h, pet, pet_mode="pixel", x=47, y=60)
        h.write(pet, h.event(pet, "mode", dict(pet_mode="pixel")))
        menu, opened = show_menu(h, pet)
        h.write(menu, *menu_frames(opened, "pixel"))
        h.until(lambda _: bool(h.saved()["models"]))
        model = h.saved()["models"][0]
        assert model["window_x"] == 20
        assert model["pixel_window_placement"]["x"] == 47
        assert model["pet_mode"] == "live2d"


def test_outgoing_pixel_position_after_switch_uses_event_mode(tmp_path):
    with running(tmp_path, config=dict(models=[MODEL])) as h:
        placement(h, h.pet(), pet_mode="pixel", x=40, y=50)
        model = h.saved()["models"][0]
        assert model["pixel_window_placement"] == {"x": 40, "y": 50}
        assert "window_x" not in model and model["pet_mode"] == "live2d"


def test_pixel_switch_sends_only_models_patch_and_preserves_other_settings(tmp_path):
    with running(tmp_path, config=dict(models=[MODEL], fps=73)) as h:
        (tmp_path / "pixels").mkdir()
        for name in ("anon.webp", "frames.json"):
            (tmp_path / "pixels" / name).touch()
        pet = h.pet()
        menu, opened = show_menu(h, pet)
        assert any(item["action"] == "pixel" for item in opened["items"])
        assert h.saved()["models"] == [MODEL]
        h.write(menu, *menu_frames(opened, "pixel"))
        patch = payload(h.wait_line(pet, "control", "SETTINGS\t"))
        assert patch == {"models": [dict(MODEL, pet_mode="pixel")]}
        assert h.saved()["fps"] == 73 and h.saved()["models"] == patch["models"]


def test_native_overlay_can_be_enabled_without_an_external_chat_event(tmp_path):
    with running(tmp_path) as h:
        h.pet()
        h.call("config.patch", changes={"compact_ai_window_enabled": True})
        assert h.compact_wait(h.child("compact"), "show")["character"] == "anon"


def test_import_notification_reconfigures_existing_native_overlay(tmp_path):
    with running(tmp_path, options=("--settings",)) as h:
        pet = h.pet()
        changes = dict(llm_custom_system_prompt="private test value", compact_ai_window_enabled=True)
        op = f"import:{time.monotonic_ns()}:fixture"
        assert h.applied(h.child("settings"), changes, operation=op)["accepted"]
        assert h.compact_wait(h.child("compact"), "show")["character"] == "anon"
        keys = payload(h.wait_line(pet, "control", "SETTINGS\t"))
        assert isinstance(keys, list) and "compact_ai_window_enabled" in keys and "private test value" not in keys


def music_path(h, pid, *, previous=None):
    def next_path():
        notifications = h.recorded(pid, "control", "NATIVE_MUSIC_SOURCE\t")
        if notifications:
            path = payload(notifications[-1])["path"]
            return path if path != previous else None
    h.until(lambda _: next_path())
    return Path(next_path())


def test_music_settings_only_manage_service_and_never_send_scales(tmp_path):
    with running(tmp_path) as h:
        pet = h.pet()
        h.call("config.patch", changes={"music_bounce_enabled": True})
        if os.name == "nt":
            assert music_path(h, pet).stat().st_size == 40
        for _ in range(100):
            state = h.status()
            assert all(c["kind"] != "radial" for c in state["children"])
            assert sum(c["kind"] == "music" for c in state["children"]) == int(os.name == "nt")
        assert not any("music_scale" in line for lane in ("control", "broadcast") for line in h.logs(pet, lane))
        h.call("config.patch", changes={"music_bounce_enabled": False})
        h.until(lambda s: all(c["kind"] != "music" for c in s["children"]))


def test_all_paused_roles_stop_shared_service_and_one_resuming_restarts_it(tmp_path):
    with running(tmp_path, config=dict(music_bounce_enabled=True), roles=("anon", "rana")) as h:
        a, b = h.pet(), h.pet("rana")
        if os.name != "nt":
            assert all(c["kind"] != "music" for c in h.status()["children"])
            return
        first = h.child("music")
        h.write(a, h.event(a, "music_active", {"active": False}),
                h.event(a, "presentation", dict(visible=True, pressed=True)))
        h.until(lambda s: s["pets"][0]["pressed"])
        assert h.child("music") == first
        h.write(b, h.event(b, "music_active", {"active": False}))
        h.until(lambda s: all(c["kind"] != "music" for c in s["children"]))
        h.write(a, h.event(a, "music_active", {"active": True}))
        assert h.child("music", different=first) != first


def test_music_source_changes_use_reliable_control_lane(tmp_path):
    with running(tmp_path) as h:
        pet = h.pet()
        h.call("config.patch", changes=dict(music_bounce_enabled=True))
        if os.name == "nt":
            path = music_path(h, pet)
            assert path.is_absolute() and path.name.startswith("music-")
            assert not h.recorded(pet, "broadcast", "NATIVE_MUSIC_SOURCE\t")
            h.call("config.patch", changes=dict(music_bounce_enabled=False))
            h.until(lambda _: payload(h.recorded(pet, "control", "NATIVE_MUSIC_SOURCE\t")[-1]) == {"path": None})
            h.until(lambda _: not path.exists())
        else:
            assert not h.recorded(pet, "control", "NATIVE_MUSIC_SOURCE\t")


def test_menu_relay_preserves_the_native_click_monitor(tmp_path):
    with running(tmp_path) as h:
        position = dict(x=2720, y=600, coordinate_space="native_physical",
                        screen_name="secondary", screen_geometry=[1920, 0, 2560, 1440])
        _, data = show_menu(h, h.pet(), **position)
        assert data["character_id"] == "anon"
        assert {key: data[key] for key in position} == position


def test_menu_supplies_chat_context_from_live_role_and_drops_forged_descriptor(tmp_path):
    with running(tmp_path, roles=("anon", "香澄")) as h:
        pet = h.pet("香澄")
        point = dict(x=-1620, y=11, w=220, h=431, instance=h.start(pet)["id"], character="香澄")
        h.write(pet, dict(op="lossy", line="PEER_POS\t" + json.dumps(point)))
        h.until(lambda s: s["pets"][1]["position"]["x"] == -1620)
        menu, opened = show_menu(h, pet, chat=dict(group_characters=["forged"], hook=False))
        assert "chat" not in opened and "forged" not in json.dumps(opened)
        h.write(menu, *menu_frames(opened, "chat"))
        chat = h.child("chat")
        args = h.start(chat)["args"]
        assert args[args.index("--character") + 1] == "香澄"
        assert json.loads(args[args.index("--group-characters") + 1]) == ["anon", "香澄"]
        assert [int(args[args.index("--pet-" + k) + 1]) for k in "xywh"] == [-1620, 11, 220, 431]
        assert not h.start(menu)["inherited_plugin_auth"]
        assert not h.recorded(menu, "stdin", "CHAT_CONFIG")


def test_chat_approval_stays_in_current_rust_menu_after_plugin_dispatch(tmp_path):
    # Real Lua veto/rewrites run in test_native_radial.test_plugin_buttons_hooks_and_role_identity.
    with running(tmp_path) as h:
        pet = h.pet()
        menu, first = show_menu(h, pet)
        second_menu, second = show_menu(h, pet, count=2)
        assert menu == second_menu and first["request_id"] != second["request_id"]
        h.write(menu, *menu_frames(first, "chat"), *menu_frames(second, "motion"))
        assert payload(h.wait_line(pet, "control", "NATIVE_CONTROL\t"))["command"] == "motion"
        h.write(menu, menu_frames(second, "chat")[-1], dict(op="exit"))
        state = h.until(lambda s: all(c["pid"] != menu for c in s["children"]))
        assert all(c["kind"] != "chat" for c in state["children"])


def test_screen_target_requires_matching_presented_instance(tmp_path):
    with running(tmp_path, plans=("pet.unready",)) as h:
        pet = h.child("pet", ready=False)
        h.wait_line(pet, "attached", "pet")
        h.write(pet, h.event(pet, "ready", {"headless": True, "pet_mode": "live2d"}))
        h.child("pet")
        assert not h.status()["pets"][0]["visible"]
        rejected = h.call("diagnostics.ipc")["rejected"]
        h.write(pet, h.event(pet, "presentation", {"visible": True}, instance="previous"))
        h.until(lambda _: h.call("diagnostics.ipc")["rejected"] > rejected)
        assert not h.status()["pets"][0]["visible"]
        event = h.event(pet, "presentation", dict(visible=True, pressed=True))
        position = dict(character="anon", instance=h.start(pet)["id"], x=-10, y=0, w=280, h=350)
        h.write(pet, dict(op="lossy", line="PEER_POS\t" + json.dumps(position)), event)
        assert h.pet() == pet and h.status()["pets"][0]["pressed"]
        h.call("runtime.subscribe", topics=["pet.event"])
        h.write(pet, event, h.event(pet, "presentation", dict(visible=True, pressed=False)))
        state = h.until(lambda s: not s["pets"][0]["pressed"])
        assert state["pets"][0]["instance"] == position["instance"]
        assert len(h.events) == 1 and h.events[0]["data"]["data"]["pressed"] is False
        h.write(pet, h.event(pet, "presentation", {"visible": False}))
        h.until(lambda s: not s["pets"][0]["visible"])
        h.write(pet, dict(op="exit"))
        h.until(lambda s: not s["pets"])


def test_failed_service_launch_releases_menu_channels_and_chat(tmp_path):
    with running(tmp_path, missing=("bandori-radial", "chat_process")) as h:
        pet = h.pet()
        for method in ("chat.open", "radial.open"):
            result = h.receive(h.request(method, character="anon"))
            assert "error" in result and "result" not in result
        assert not list(tmp_path.rglob("radial-*.shm"))
        assert [c["kind"] for c in h.status()["children"]] == ["pet"]
        assert h.pet() == pet


def test_missing_chat_host_reports_once_and_leaves_no_overlay(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=True,
                  chat_integration_overlay_enabled=True)
    with running(tmp_path, missing=("chat_process",), config=config) as h:
        pet = h.pet()
        assert "error" in h.receive(h.request("chat.open", character="anon"))
        h.write(pet, 'CHAT_EVENT\t{"character":"anon","text":"offline"}',
                h.event(pet, "hover", dict(inside=True)),
                h.event(pet, "presentation", dict(visible=True, pressed=True)))
        state = h.until(lambda s: s["pets"][0]["pressed"])
        assert [c["kind"] for c in state["children"]] == ["pet"] and not state["compact"]
    assert sum("missing native component bandori-chat" in e for e in h.errors) == 1


@pytest.mark.parametrize("late", [False, True], ids=["ready-before-shutdown", "attach-after-shutdown"])
def test_external_quit_waits_for_service_chat_and_menu(tmp_path, late):
    with running(tmp_path, options=("--chat",), plans=("chat.unready",) if late else ()) as h:
        pet = h.pet()
        chat = h.child("chat", ready=not late)
        assert "--chat" in h.start(chat)["args"]
        menu, data = show_menu(h, pet)
        assert data["character_id"] == "anon"
        command_path = Path(h.start(menu)["args"][-1])
        assert command_path.is_file() and h.children[chat].is_running()
        h.proc.stdin.close()
    assert h.logs(menu, "commands")[-1] == "EXIT"
    assert h.logs(chat, "stdin")[-1] == '{"kind":"shutdown"}'
    assert h.logs(menu, "done") == ["radial"] and h.logs(chat, "done") == ["chat"]
    assert not command_path.exists()
    assert not any("forced child termination" in e for e in h.errors)
