"""Native chat process ownership and private IPC. Gateway cases live in
test_native_chat_plugins, pet-services companion and bandori-host services."""
import json
from pathlib import Path
import sys
import time

import pytest

from bandori_core import native_chat
from tests.native_runtime import running


@pytest.mark.parametrize(("platform", "name"), [("win32", "bandori-chat.exe"), ("linux", "bandori-chat")])
def test_source_discovery_ignores_obsolete_pet_workspace(tmp_path, monkeypatch, platform, name):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("BANDORI_RUST_CHAT_EXE", raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    for profile in ("release", "debug"):
        stale = tmp_path / "native" / "pet_backend" / "target" / profile / name
        stale.parent.mkdir(parents=True)
        stale.touch()
    with pytest.raises(FileNotFoundError, match="native/chat/Cargo.toml"):
        native_chat.executable(tmp_path)
    for profile in ("debug", "release"):
        current = tmp_path / "native" / "chat" / "target" / profile / name
        current.parent.mkdir(parents=True)
        current.touch()
        assert native_chat.executable(tmp_path) == current.resolve()


@pytest.mark.parametrize("relative", [True, False])
def test_cargo_target_and_explicit_binary_are_authoritative(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("BANDORI_RUST_CHAT_EXE", raising=False)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "source"
    target = tmp_path / "另一个构建 目录"
    name = "bandori-chat.exe" if sys.platform == "win32" else "bandori-chat"
    default = root / "native" / "chat" / "target" / "release" / name
    default.parent.mkdir(parents=True)
    default.touch()
    monkeypatch.setenv("CARGO_TARGET_DIR", target.name if relative else str(target))
    with pytest.raises(FileNotFoundError):
        native_chat.executable(root)
    custom = target / "debug" / name
    custom.parent.mkdir(parents=True)
    custom.touch()
    assert native_chat.executable(root) == custom.resolve()
    override = tmp_path / "override.exe"
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(override))
    with pytest.raises(FileNotFoundError, match="BANDORI_RUST_CHAT_EXE"):
        native_chat.executable(root)
    override.touch()
    assert native_chat.executable(root) == override.resolve()


def test_source_modes_use_different_locks_and_same_executable(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=False)
    with running(tmp_path, config=config) as h:
        h.pet()
        h.call("chat.open", character="anon")
        chat, compact = h.child("chat"), h.child("compact")
        assert h.children[chat].exe() == h.children[compact].exe()
        flags, args = (h.start(p)["args"] for p in (chat, compact))
        assert "--chat" in flags and "--start-private-chat" in flags
        assert "--compact" in args and "--chat" not in args
        assert flags[flags.index("--lock") + 1] != args[args.index("--lock") + 1]
        for option in ("--inbound", "--reliable-inbound", "--broadcast", "--control"):
            path = flags[flags.index(option) + 1]
            assert path == args[args.index(option) + 1]
            assert Path(path).is_file()
        for pid in (chat, compact):
            assert not h.start(pid)["inherited_plugin_auth"]


@pytest.mark.parametrize(("platform", "name"), [
    ("win32", "chat_process.exe"), ("linux", "chat_process"), ("darwin", "chat_process"),
])
def test_frozen_app_uses_bundled_chat_without_source_overrides(tmp_path, monkeypatch, platform, name):
    packaged = tmp_path / name
    packaged.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    override = tmp_path / "override.exe"
    override.touch()
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(override))
    assert native_chat.executable(tmp_path) == packaged.resolve()
    packaged.unlink()
    with pytest.raises(FileNotFoundError, match="Missing packaged"):
        native_chat.executable(tmp_path)


def compact_state(**data):
    return json.dumps(dict(kind="compact", command="state", character="anon", data=data), ensure_ascii=False)


def test_hidden_draft_survives_idle_release_without_blocking_passive_messages(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=False)
    with running(tmp_path, config=config) as h:
        h.pet()
        child = h.child("compact")
        h.write(child, compact_state(visible=False, draft=False, parked=True))
        h.until(lambda s: s["compact"]["anon"].get("parked"))
        h.call("config.patch", changes=dict(compact_ai_window_enabled=False))
        h.compact_wait(child, "hide")
        time.sleep(0.8)
        state = h.status()["compact"]["anon"]
        assert state["parked"] and not state["busy"] and not state["draft"]
        assert h.children[child].is_running()
        h.write(child, compact_state(visible=False, draft=False, parked=False))
        h.until(lambda s: not s["compact"] and all(c["pid"] != child for c in s["children"]))
        assert not h.children[child].is_running()


def test_private_pipe_handles_fragmented_frames_and_eof(tmp_path):
    config = dict(compact_ai_window_enabled=True, compact_ai_window_auto_hide=False)
    with running(tmp_path, config=config) as h:
        pet = h.pet()
        child = h.child("compact")
        assert not h.start(child)["inherited_plugin_auth"]
        frame = compact_state(visible=True, draft=True, label="拼接窗口 🎨", instance=h.start(pet)["id"])
        h.write(child, dict(op="fragment", line=frame))
        h.until(lambda s: s["compact"]["anon"].get("draft"))
        h.write(child, compact_state(draft=False, instance="retired"), dict(op="exit"))
        h.until(lambda s: not s["compact"] and all(c["pid"] != child for c in s["children"]))
        assert h.pet() == pet and not h.children[child].is_running()


@pytest.mark.parametrize("delegated", [False, True])
def test_only_delegated_instance_can_exit_without_a_handshake(tmp_path, delegated):
    with running(tmp_path, plans=("chat.unready",)) as h:
        h.pet()
        h.call("chat.open", character="anon")
        child = h.child("chat", ready=False)
        if delegated:
            h.write(child, json.dumps({"kind": "delegated", "compact": False}))
        else:
            h.write(child, dict(op="exit"))
        h.until(lambda s: all(c["pid"] != child for c in s["children"]))
    assert sum("startup handshake" in e for e in h.errors) == (0 if delegated else 1)


def test_private_chat_gateway_ignores_retired_radial_and_cannot_be_replaced_by_frames(tmp_path):
    with running(tmp_path) as h:
        h.pet()
        h.call("radial.open", character="anon", x=70, y=30)
        menu = h.child("radial")
        h.wait_line(menu, "commands", "SHOW\t")
        forged = 'CHAT_FRAME\t{"generation":2,"frame":{"kind":"ready","compact":false}}'
        h.write(menu, forged, "ACK")
        h.wait_line(menu, "script", "0")
        h.call("chat.open", character="anon")
        first = h.child("chat")
        assert h.start(first)["kind"] == "chat"
        h.write(first, dict(op="exit"))
        h.until(lambda s: all(c["pid"] != first for c in s["children"]))
        h.call("chat.open", character="anon")
        second = h.child("chat", different=first)
        h.write(menu, 'CHAT_EXIT\t{"generation":2}', forged, dict(op="exit"))
        h.until(lambda s: all(c["pid"] != menu for c in s["children"]))
        h.call("chat.open", character="anon")
        h.until(lambda _: any(json.loads(f)["kind"] == "focus" for f in h.logs(second, "stdin")))
        assert h.child("chat") == second
        assert not h.recorded(menu, "stdin", "CHAT_")
        assert h.call("diagnostics.ipc")["dropped_reliable"] == 0
