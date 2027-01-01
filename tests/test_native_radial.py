"""Drive the production Rust owner, mapped queue, plugin worker and desktop menu."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from tests.native_runtime import EXT, Host, executable, install


def wait_until(predicate, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(0.01)
    pytest.fail("Timed out waiting for native radial operation")


@contextmanager
def managed(root, *, plugins=False):
    host = Host(root, plugin_home=root / "plugins" if plugins else None)
    try:
        yield host
    finally:
        try:
            host.stop()
        finally:
            if host.proc.poll() is None:
                host.proc.kill()
                host.proc.wait(timeout=5)


def frame(kind, char, request, **data):
    data.setdefault("version", 1)
    return kind + "\t" + json.dumps(dict(data, character_id=char, request_id=request), ensure_ascii=False)


def payload(line):
    return json.loads(line.partition("\t")[2])


def open_menu(host, char, index=1, **pos):
    host.call("radial.open", character=char, **pos)
    pid = host.child("radial")
    event = payload(host.wait_line(pid, "commands", "SHOW\t", index))
    assert event["character_id"] == char
    host.write(pid, frame("STATE", char, event["request_id"], state="OPEN"))
    host.until(lambda s: char in s["radial"])
    return pid, event


def command_arg(args, key):
    return args[args.index(key) + 1]


def pixel_fixture(root, name):
    pixels = root / "pixels"
    pixels.mkdir(exist_ok=True)
    (pixels / "frames.json").write_text("{}", encoding="utf-8")
    (pixels / (name + ".webp")).touch()


@pytest.mark.parametrize("layout", ["debug", "release", "target", "override", "invalid", "packaged", "missing"])
def test_source_and_frozen_discovery(tmp_path, monkeypatch, layout):
    root = install(tmp_path / "安装 目录", missing=("settings_process", "bandori-radial"))
    name = "bandori-radial" + EXT
    source = executable("examples/runtime_peer")
    profile = "release" if layout == "release" else "debug"
    target = root / "native/chat/target"
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    if layout == "target":
        target = root / "编译 目录"
        monkeypatch.setenv("CARGO_TARGET_DIR", "编译 目录")
    path = target / profile / name
    if layout == "packaged":
        path = root / name
    elif layout != "missing":
        (root / "settings_process.py").touch()
    if layout in ("override", "packaged", "invalid", "missing"):
        override = root / ("定制 轮盘" + EXT)
        if layout in ("override", "missing"):
            shutil.copy2(source, override)
        if layout == "override":
            path = override
        original = subprocess.Popen

        def launch(*args, env, **kwargs):
            return original(*args, env=dict(env, BANDORI_RUST_RADIAL_EXE=str(override)), **kwargs)

        monkeypatch.setattr(subprocess, "Popen", launch)
    if layout not in ("override", "missing"):
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, path)
    with managed(root) as host:
        host.pet()
        if layout in ("invalid", "missing"):
            assert "error" in host.receive(host.request("radial.open", character="anon"))
            assert not any(c["kind"] == "radial" for c in host.status()["children"])
            assert not list(root.rglob("radial-*.shm"))
        else:
            pid, _ = open_menu(host, "anon")
            assert Path(psutil.Process(pid).exe()).resolve() == path.resolve()


def test_snapshot_keeps_primary_first_and_mixed_dpi_offsets(monkeypatch):
    from PySide6.QtCore import QPoint, QRect
    from tools.benchmarks import radial_visual

    def screen(name, x, scale):
        return SimpleNamespace(name=lambda: name, geometry=lambda: QRect(x, -100, 1280, 720),
                               availableGeometry=lambda: QRect(x, -100, 1280, 680), devicePixelRatio=lambda: scale)

    first, second = screen("first", 0, 1), screen("second", -2560, 2)
    app = Mock(screens=lambda: [second, first], primaryScreen=lambda: first)
    snapshot = radial_visual.desktop_snapshot(app, QPoint(-300, 120))
    assert snapshot["cursor"] == [-300, 120]
    assert snapshot["screens"][0]["name"] == "first"
    assert snapshot["screens"][1] == dict(name="second", geometry=(-2560, -100, 1280, 720),
                                         available=(-2560, -100, 1280, 680), scale=2)


def test_lazy_start_flood_before_ready_and_idle_after_ack(tmp_path):
    root = install(tmp_path, roles=("愛音", "bob"), plans=("radial.unready",))
    pixel_fixture(root, "bob")
    with managed(root) as host:
        host.pet("愛音")
        host.pet("bob")
        assert not any(c["kind"] == "radial" for c in host.status()["children"])
        for i in range(200):
            host.call("radial.open", character="愛音" if i % 2 else "bob", x=-i, y=3, screen_geometry=[])
        pid = host.child("radial", ready=False)
        host.wait_line(pid, "attached", "radial")
        assert not host.logs(pid, "commands")
        host.write(pid, "READY")
        assert host.child("radial") == pid
        host.wait_line(pid, "commands", "SHOW\t", 200)
        host.wait_line(pid, "stdin", "WAKE", 200)
        assert len(host.logs(pid, "commands")) == 200
        assert host.logs(pid, "stdin") == ["WAKE"] * 200
        for i, line in enumerate(host.logs(pid, "commands")):
            data = payload(line)
            assert data["version"] == 1 and data["request_id"] == i + 1
            assert data["character_id"] == ("愛音" if i % 2 else "bob") and data["x"] == -i
            assert "screen_geometry" not in data
            # Only the Rust owner constructs chat command lines in this architecture.
            assert {"program", "args", "chat"}.isdisjoint(data)
            actions = [item["action"] for item in data["items"]]
            assert actions == ["chat", "costume", "motion"] + ([] if i % 2 else ["pixel"])
        assert len([c for c in host.status()["children"] if c["kind"] == "radial"]) == 1


@pytest.mark.parametrize("plan,forced", [("slow-close", False), ("slow-hide", True), ("stuck-close", True)])
def test_chat_terminal_ack_allows_bounded_cleanup(tmp_path, plan, forced):
    root = install(tmp_path, plans=("chat." + plan,))
    with managed(root) as host:
        host.pet()
        host.call("chat.open")
        pid = host.child("chat")
        host.expected_exit = int(forced)
    assert host.logs(pid, "done") == ([] if forced else ["chat"])
    assert sum("forced child termination" in e for e in host.errors) == int(forced)


def test_exit_slot_survives_stalled_consumer(tmp_path):
    root = install(tmp_path, plans=("radial.noack", "radial.unready"))
    with managed(root) as host:
        host.pet()
        for _ in range(50):
            host.call("radial.open", character="anon")
        pid = host.child("radial", ready=False)
        host.write(pid, "READY")
        host.wait_line(pid, "commands", "SHOW\t", 7)
        path = Path(command_arg(host.start(pid)["args"], "--commands"))
        assert path.exists() and len(host.logs(pid, "commands")) == 7
    assert host.logs(pid, "commands")[-1] == "EXIT"
    assert len(host.logs(pid, "commands")) == 8
    assert not path.exists()


@pytest.mark.parametrize("plan", ["noack", "unready"])
def test_deadline_reaps_unresponsive_menu_and_reopens_cleanly(tmp_path, plan):
    root = install(tmp_path, plans=("radial." + plan,))
    with managed(root) as host:
        host.pet()
        host.call("radial.open", character="anon")
        pid = host.child("radial", ready=plan == "noack")
        if plan == "noack":
            host.wait_line(pid, "commands", "SHOW\t")
        path = Path(command_arg(host.start(pid)["args"], "--commands"))
        host.until(lambda s: not any(c["pid"] == pid for c in s["children"]), timeout=15)
        assert not path.exists()
        (root / "fixture" / ("radial." + plan)).unlink()
        replacement, event = open_menu(host, "anon")
        assert replacement != pid and event["request_id"] == 2
        host.write(replacement, frame("ACT", "anon", 1, action="chat"),
                   frame("STATE", "anon", 2, state="CLOSED"))
        host.until(lambda s: not s["radial"])
        assert not any(c["kind"] == "chat" for c in host.status()["children"])


def test_context_cannot_override_chat_launch_or_route_stale_private_frames(tmp_path):
    root = install(tmp_path, roles=("あ", "bob"))
    with managed(root) as host:
        pet = host.pet("あ")
        host.pet("bob")
        pos = {"character": "あ", "instance": host.start(pet)["id"], "x": -1900, "y": 20, "w": 460, "h": 530}
        host.write(pet, {"op": "lossy", "line": "PEER_POS\t" + json.dumps(pos)})
        host.until(lambda s: any(p["character"] == "あ" and p["position"]["x"] == -1900 for p in s["pets"]))
        spoof = {"program": "untrusted", "args": ["--headless", "--compact"],
                 "group_characters": ["--compact"], "pet": [0, 0, 1, 1]}
        menu, event = open_menu(host, "あ", chat=spoof, **spoof)
        assert set(spoof).isdisjoint(event) and "chat" not in event
        host.write(menu, "CHAT_CONFIG\t" + json.dumps(spoof),
                   frame("ACT", "あ", event["request_id"], action="chat", chat=spoof, **spoof))
        chat = host.child("chat")
        flags = host.start(chat)["args"]
        assert {"--chat", "--stdio", "--start-private-chat"}.issubset(flags)
        assert {"--headless", "--compact", "untrusted"}.isdisjoint(flags)
        assert command_arg(flags, "--character") == "あ"
        assert json.loads(command_arg(flags, "--group-characters")) == ["あ", "bob"]
        assert [int(command_arg(flags, "--pet-" + k)) for k in ("x", "y", "w", "h")] == [-1900, 20, 460, 530]
        host.write(menu, 'CHAT_FRAME\t{"generation":1,"frame":{"kind":"shutdown"}}',
                   'CHAT_EXIT\t{"generation":1}', frame("STATE", "あ", event["request_id"], state="CLOSED"))
        host.until(lambda s: not s["radial"])
        assert host.child("chat") == chat and psutil.Process(chat).ppid() == host.proc.pid


def test_role_session_routing_rejects_stale_actions_and_duplicate_events(tmp_path):
    root = install(tmp_path, roles=("愛音", "bob"))
    pixel_fixture(root, "bob")
    with managed(root) as host:
        pet = host.pet("愛音")
        host.pet("bob")
        pid, _ = open_menu(host, "愛音")
        open_menu(host, "bob", 2)
        open_menu(host, "愛音", 3)
        stale = [frame("STATE", "愛音", 1, state="CLOSED")]
        for char, req in [("愛音", 1), ("bob", 3), ("愛音", 2), ("bob", True), ("bob", 2.0)]:
            stale.extend([frame("ACT", char, req, action="chat"), frame("LOCK", char, req, locked=True)])
        host.write(pid, *stale, frame("ACT", "bob", 2, version=2, action="chat"),
                   frame("ACT", "愛音", 3, action="pixel"), frame("ACT", "愛音", 3, action="costume"),
                   frame("ACT", "愛音", 3, action="costume"))
        settings = host.child("settings")
        args = host.start(settings)["args"]
        assert command_arg(args, "--character") == "愛音" and command_arg(args, "--start-on-costumes") == "1"
        assert not host.saved().get("drag_locked")
        assert not any(c["kind"] == "chat" for c in host.status()["children"])
        open_menu(host, "愛音", 4)
        host.write(pid, frame("ACT", "愛音", 4, action="motion"))
        info = payload(host.wait_line(pet, "control", "NATIVE_CONTROL\t"))
        assert info["character"] == "愛音" and info["command"] == "motion"
        host.write(pid, frame("ACT", "bob", 2, action="pixel"), frame("ACT", "bob", 2, action="pixel"))
        host.until(lambda _: host.saved()["models"][1].get("pet_mode") == "pixel")
        host.pet("bob")
        assert not host.recorded(settings, "control", "SHOW_COSTUMES")
        open_menu(host, "bob", 5)
        host.write(pid, frame("ACT", "bob", 5, action="pixel"))
        host.until(lambda _: host.saved()["models"][1].get("pet_mode") == "live2d")


def test_lock_persistence_sync_and_relayout_only_while_visible(tmp_path):
    root = install(tmp_path)
    with managed(root) as host:
        pet = host.pet()
        pid, _ = open_menu(host, "anon")
        host.write(pid, frame("LOCK", "anon", 1, locked=True))
        assert payload(host.wait_line(pid, "commands", "SYNC\t")) == {"version": 1, "locked": True}
        assert host.saved()["drag_locked"]
        assert payload(host.wait_line(pet, "control", "SETTINGS\t"))["drag_locked"]
        # Make only the fixture's config unwritable, then restore it verbatim.
        config = root / "config.json"
        backup = root / "backup.json"
        config.replace(backup)
        config.mkdir()
        try:
            host.write(pid, frame("LOCK", "anon", 1, locked=False))
            assert payload(host.wait_line(pid, "commands", "SYNC\t", 2)) == {"version": 1, "locked": True}
        finally:
            config.rmdir()
            backup.replace(config)
        host.write(pid, frame("STATE", "anon", 1, state="CLOSED"),
                   frame("STATE", "anon", 1, state="OPEN"), frame("LOCK", "anon", 1, locked=False))
        host.until(lambda s: not s["radial"])
        host.call("config.patch", changes={"drag_locked": False})
        open_menu(host, "anon", 2)
        assert len(host.recorded(pid, "commands", "SYNC\t")) == 2


def test_center_flip_finishes_during_item_dismiss_only_for_current_session(tmp_path):
    with managed(install(tmp_path, roles=("bob",))) as host:
        host.pet("bob")
        pid, _ = open_menu(host, "bob")
        host.write(pid, frame("ACT", "bob", 1, action="costume"), frame("ACT", "bob", 1, action="costume"),
                   frame("LOCK", "bob", 1, locked=True), frame("STATE", "bob", 1, state="CLOSED"),
                   frame("LOCK", "bob", 1, locked=False))
        settings = host.child("settings")
        host.until(lambda s: not s["radial"] and host.saved().get("drag_locked"))
        assert command_arg(host.start(settings)["args"], "--character") == "bob"
        assert not host.recorded(settings, "control", "SHOW_COSTUMES")


def test_retiring_a_role_keeps_others_open(tmp_path):
    with managed(install(tmp_path, roles=("愛音", "bob"))) as host:
        retiring = host.pet("愛音")
        host.pet("bob")
        pid, _ = open_menu(host, "愛音")
        open_menu(host, "bob", 2)
        host.write(retiring, {"op": "exit"})
        assert payload(host.wait_line(pid, "commands", "DROP\t")) == {
            "version": 1, "character_id": "愛音", "request_id": 1,
        }
        host.write(pid, frame("ACT", "愛音", 1, action="costume"), frame("ACT", "bob", 2, action="costume"))
        settings = host.child("settings")
        assert command_arg(host.start(settings)["args"], "--character") == "bob"
        assert host.status()["radial"] == ["bob"] and host.child("radial") == pid


RADIAL_PLUGIN = "org.test.radial"


def prepare_plugin(root):
    from plugin_system.paths import plugin_paths
    from tests.native_plugin_host import NativeHost, binary

    shutil.copy2(binary("bandori-lua-worker"), root / ("bandori-lua-worker" + EXT))
    source = root / "sample"
    source.mkdir()
    (source / "plugin.json").write_text(json.dumps({
        "id": RADIAL_PLUGIN, "name": "Menu", "version": "1.0.0", "schema_version": 1,
        "language": "lua", "execution": "managed", "api": ">=1.0,<2.0", "app": ">=3.1.4,<4.0",
        "entrypoints": {"worker": "main.lua"},
        "permissions": {
            "events": {"observe": ["radial.action", "pet.clicked"], "intercept": ["radial.action.before"]},
            "ui": {"radial_menu": True}, "chat": {"window": True, "read": True},
        },
    }), encoding="utf-8")
    (source / "main.lua").write_text("""
local plugin = {}
function plugin.activate(ctx)
    ctx.ui.register({location="radial_menu",id="one",label="我的按钮",glyph="🪄"})
    ctx.ui.register({location="radial_menu",id="two",color={0,70,255},enabled=false})
    ctx.events.on("radial.action.before", function(data)
        if data.action == "chat" then return nil end
        local n = ctx.storage.get("count",0) + 1
        ctx.storage.set("count",n)
        if n == 1 then return {action="cancel"} end
        if n == 2 then return {patch={action="costume",character="bob"}} end
    end)
    ctx.events.on("radial.action", function(data) ctx.storage.set("action", data) end)
    ctx.events.on("pet.clicked", function(data)
        if data.data.operation == "start" then
            ctx.services.call("windows.open_chat",{show=false})
        else
            local result = ctx.services.call("chat.info",{})
            ctx.storage.set("active",result.character)
        end
    end)
end
return plugin
""", encoding="utf-8")
    paths = plugin_paths(root / "plugins")
    with NativeHost(paths) as installer:
        installer.install(source)
        installer.wait_ready(RADIAL_PLUGIN)
    return paths.data / RADIAL_PLUGIN / "storage.json"


def stored(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def test_plugin_buttons_hooks_and_role_identity(tmp_path):
    root = install(tmp_path, roles=("愛音", "bob"))
    path = prepare_plugin(root)
    with managed(root, plugins=True) as host:
        host.pet("愛音")
        host.until(lambda _: host.call("plugin.status").get(RADIAL_PLUGIN, {}).get("ready"))
        pid = None
        # Coalesced registration notices update the application snapshot.
        for index in range(1, 10):
            pid, data = open_menu(host, "愛音", index)
            if len(data["items"]) == 5:
                break
        selection = f"plugin:{RADIAL_PLUGIN}:one"
        disabled = f"plugin:{RADIAL_PLUGIN}:two"
        assert data["items"][-2] == dict(action=selection, label="我的按钮", glyph="🪄", color=[91, 91, 116], enabled=True)
        assert not data["items"][-1]["enabled"] and data["items"][-1]["color"] == [0, 70, 255]
        for turn in range(1, 4):
            if turn > 1:
                _, data = open_menu(host, "愛音", index + turn - 1)
            request = data["request_id"]
            host.write(pid, frame("ACT", "愛音", request, action=disabled),
                       frame("ACT", "愛音", request, action=selection))
            wait_until(lambda: stored(path).get("count") == turn)
            if turn == 2:
                settings = host.child("settings")
                assert command_arg(host.start(settings)["args"], "--character") == "愛音"
        wait_until(lambda: stored(path).get("action"))
        assert stored(path) == {"count": 3, "action": {"character": "愛音", "action": selection}}


@pytest.mark.parametrize("safe_mode", [False, True])
def test_native_radial_extension_respects_safe_mode_and_loads_once(tmp_path, safe_mode):
    from plugin_system.paths import PluginStateStore, plugin_paths
    from tests.native_plugin_host import NativeHost

    paths = plugin_paths(tmp_path / "plugins")
    plugin_id = "com.example.menu"
    manifest = {
        "id": plugin_id, "name": "Menu", "version": "1.0.0", "schema_version": 1,
        "language": "python", "execution": "native", "api": ">=1.0,<2.0", "app": ">=3.1.4,<4.0",
        "entrypoints": {"radial": "menu.py"}, "permissions": {}, "platforms": ["windows", "macos", "linux"],
    }
    (tmp_path / "menu.py").write_text("""
def activate_native(host):
    host.api.storage.set("starts", host.api.storage.get("starts", 0) + 1)
    host.api.ui.register({"location":"radial_menu", "id":"extra", "glyph":"+"})
    def before(data):
        return {"patch": {"action":"costume"}} if data["action"].endswith(":extra") else None
    host.api.events.on("radial.action.before", before)
""", encoding="utf-8")
    PluginStateStore(paths).set_plugin(plugin_id, {
        "execution": "native", "enabled": True, "active_version": "1.0.0",
        "versions": {"1.0.0": {"manifest": manifest, "path": str(tmp_path)}},
    })
    with NativeHost(paths, safe_mode=safe_mode) as host:
        params = {"kind": "ui", "location": "radial_menu"}
        if safe_mode:
            assert not host.admin("status")
            assert not host.request("component.contributions.list", params)
            assert not host.storage_path(plugin_id).exists()
            return
        host.wait_ready("native:radial")
        for character in ("愛音", "bob"):
            item, = host.request("component.contributions.list", params)
            assert item["plugin_id"] == plugin_id and item["id"] == "extra"
            action = f"plugin:{plugin_id}:extra"
            result = host.dispatch_event("radial.action.before", {"character": character, "action": action})
            assert result["payload"] == {"character": character, "action": "costume"}
        assert host.read_storage(plugin_id)["starts"] == 1
    assert not PluginStateStore(paths).load()["native_startup_journal"]


@pytest.mark.skipif(not os.getenv("BANDORI_RUST_RADIAL_EXE"), reason="Desktop test requires BANDORI_RUST_RADIAL_EXE")
def test_shared_desktop_host_reopen_drop_crash_and_restart(tmp_path):
    chars = [f"角色{i}" for i in range(10)]
    root = install(tmp_path, roles=chars, missing=("bandori-radial",))
    binary = root / ("bandori-radial" + EXT)
    shutil.copy2(os.environ["BANDORI_RUST_RADIAL_EXE"], binary)
    with managed(root) as host:
        for char in chars:
            host.pet(char)
        for i in range(50):
            host.call("radial.open", character=chars[i % len(chars)], x=160 + i * 15, y=400)
        pid = host.child("radial")
        host.until(lambda s: set(s["radial"]) == set(chars), timeout=15)
        proc = psutil.Process(pid)
        assert Path(proc.exe()).resolve() == binary.resolve()
        assert not proc.children()
        if sys.platform == "win32":
            modules = [Path(area.path).name.lower() for area in proc.memory_maps()]
            assert not any(name.startswith(("qt6", "python", "pyside6")) for name in modules)
        host.write(host.pet(chars[0]), {"op": "exit"})
        host.until(lambda s: set(s["radial"]) == set(chars[1:]))
        path = Path(command_arg(proc.cmdline(), "--commands"))
        assert path.exists()
        proc.kill()
        host.until(lambda s: not s["radial"] and all(c["pid"] != pid for c in s["children"]))
        assert not path.exists()
        host.call("radial.open", character=chars[1], x=500, y=400)
        assert host.child("radial") != pid
        host.until(lambda s: s["radial"] == chars[1:2])


@pytest.mark.skipif(not os.getenv("BANDORI_RUST_RADIAL_EXE"), reason="Desktop test requires BANDORI_RUST_RADIAL_EXE")
@pytest.mark.parametrize("_trial", range(10) if sys.platform == "linux" else range(1))
def test_abrupt_parent_exit_releases_process_and_mapping(tmp_path, _trial):
    root = install(tmp_path, missing=("bandori-radial",))
    shutil.copy2(os.environ["BANDORI_RUST_RADIAL_EXE"], root / ("bandori-radial" + EXT))
    with managed(root) as host:
        host.pet()
        host.call("radial.open", character="anon", x=500, y=400)
        pid = host.child("radial")
        host.until(lambda s: s["radial"] == ["anon"])
        proc = psutil.Process(pid)
        path = Path(command_arg(proc.cmdline(), "--commands"))
        assert path.exists()
        host.proc.kill()
        host.expected_exit = host.proc.wait(timeout=5)
        assert host.expected_exit != 0
        wait_until(lambda: not proc.is_running() and not path.exists())
        _, alive = psutil.wait_procs(list(host.children.values()), timeout=5)
        assert not alive


@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("BANDORI_RUST_RADIAL_EXE"),
                    reason="Exercises the Win32 layered window adapter")
def test_windows_popup_reuse_placement_and_clicks():
    """Exercise only the test process's windows. Never move the user's pointer."""
    import ctypes as ct
    from ctypes import wintypes as win
    import queue
    import threading

    user = ct.WinDLL("user32")
    user.FindWindowExW.restype = win.HWND
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE
    previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
    lines = queue.Queue()
    process = subprocess.Popen([os.environ["BANDORI_RUST_RADIAL_EXE"], "--stdio"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def reader():
        for line in process.stdout:
            lines.put(line.decode().strip())

    def expect(kind):
        line = lines.get(timeout=10)
        command, _, raw = line.partition("\t")
        assert command == kind, line
        return json.loads(raw) if raw else None

    def owned_window():
        hwnd = win.HWND()
        pid = win.DWORD()
        while True:
            hwnd = win.HWND(user.FindWindowExW(None, hwnd, "BandoriPet.Radial", None))
            if not hwnd:
                return None
            user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            if pid.value == process.pid and user.IsWindowVisible(hwnd):
                return hwnd

    def geometry():
        hwnd = owned_window()
        if hwnd:
            r = win.RECT()
            assert user.GetWindowRect(hwnd, ct.byref(r))
            return (r.left, r.top, r.right - r.left, r.bottom - r.top)

    def click(hwnd, x, y):
        for msg in (0x200, 0x201, 0x202):  # move, press, release
            assert user.PostMessageW(hwnd, msg, 0, x | (y << 16))

    try:
        threading.Thread(target=reader, daemon=True).start()
        expect("READY")
        first = None
        for request, (x, y) in enumerate([(0, 0), (799, 0), (0, 599), (799, 599)], 1):
            screen = dict(name="test", geometry=[0, 0, 800, 600], available=[0, 0, 800, 600], scale=1.5)
            session = dict(character_id="香澄", request_id=request, version=1)
            items = [dict(action=action, label=action, color=[80, 100, 120])
                     for action in ("chat", "costume", "motion", "pixel")]
            chat = dict(pet=[0, 0, 400, 500], group_characters=["香澄"], hook=True)
            payload = dict(session, x=x, y=y, items=items, screens=[screen], chat=chat)
            process.stdin.write(("SHOW\t" + json.dumps(payload) + "\n").encode())
            process.stdin.flush()
            assert expect("STATE") == dict(session, state="OPEN")
            expect("ACK")
            target = (690 if x else -60, 390 if y else -60, 570, 570)
            wait_until(lambda: geometry() == target)
            hwnd = owned_window()
            first = first or hwnd
            assert first.value == hwnd.value
            flags = user.GetWindowLongW(hwnd, -20)
            assert flags & 0x80000 and flags & 0x80 and flags & 0x8000000 and flags & 8
        time.sleep(.25)
        click(hwnd, 285, 285)
        assert expect("LOCK") == dict(session, locked=True)
        click(hwnd, 285, 120)
        click(hwnd, 285, 120)
        assert expect("ACT") == dict(session, action="chat")
        assert expect("STATE") == dict(session, state="CLOSED")
        wait_until(lambda: not owned_window())
        # A slow plugin can still approve this click. An old request and a
        # duplicate approval must never reach the launcher. No config is set
        # in this standalone host, so a valid launch emits exactly one error.
        for request in (3, 4, 4):
            approval = dict(session, request_id=request, chat=chat)
            process.stdin.write(("CHAT\t" + json.dumps(approval) + "\n").encode())
        process.stdin.flush()
        replies = [lines.get(timeout=5) for _ in range(4)]
        assert replies.count("ACK") == 3
        assert sum(line.startswith("CHAT_ERROR\t") and "Missing Rust chat" in line for line in replies) == 1
    finally:
        user.SetThreadDpiAwarenessContext(win.HANDLE(previous))
        process.stdin.close()
        process.wait(timeout=10)
    assert process.returncode == 0
    assert lines.empty()


@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("BANDORI_RUST_RADIAL_EXE")
                    or not os.getenv("BANDORI_CHAT_TEST_EXE"), reason="Requires both Windows native binaries")
@pytest.mark.parametrize("headless", [False, True], ids=["cold", "existing"])
def test_direct_chat_without_controller_dispatch(tmp_path, headless):
    """Use only Rust processes between a Win32 click and a chat.info response."""
    import ctypes as ct
    from ctypes import wintypes as win

    root = install(tmp_path, roles=("anon", "bob"), missing=("bandori-radial", "chat_process"))
    chat_bin = root / ("chat_process" + EXT)
    shutil.copy2(os.environ["BANDORI_CHAT_TEST_EXE"], chat_bin)
    shutil.copy2(os.environ["BANDORI_RUST_RADIAL_EXE"], root / ("bandori-radial" + EXT))
    path = prepare_plugin(root)
    user = ct.WinDLL("user32")
    user.FindWindowExW.restype = win.HWND
    user.SetThreadDpiAwarenessContext.restype = win.HANDLE

    def click(char):
        host.call("radial.open", character=char, x=400, y=300)
        pid = host.child("radial")
        host.until(lambda s: char in s["radial"])
        time.sleep(.25)
        hwnd = win.HWND()
        owner = win.DWORD()
        while True:
            hwnd = win.HWND(user.FindWindowExW(None, hwnd, "BandoriPet.Radial", None))
            assert hwnd, "No visible menu for test process"
            user.GetWindowThreadProcessId(hwnd, ct.byref(owner))
            if owner.value == pid and user.IsWindowVisible(hwnd):
                break
        geometry = win.RECT()
        assert user.GetWindowRect(hwnd, ct.byref(geometry))
        side = geometry.right - geometry.left
        x, y = round(side * 190 / 380), round(side * 80 / 380)
        for msg in (0x200, 0x201, 0x202):
            assert user.PostMessageW(hwnd, msg, 0, x | (y << 16))
        host.until(lambda s: not s["radial"])
        return psutil.Process(pid)

    def expect_role(char):
        def query():
            if stored(path).get("active") == char:
                return True
            host.write(anon, host.event(anon, "clicked", {"operation": "query"}))
            time.sleep(0.1)
            return False
        wait_until(query, timeout=8)

    previous = user.SetThreadDpiAwarenessContext(win.HANDLE(-4))
    try:
        with managed(root, plugins=True) as host:
            anon = host.pet()
            bob = host.pet("bob")
            host.until(lambda _: host.call("plugin.status").get(RADIAL_PLUGIN, {}).get("ready"))
            pos = {"character": "bob", "instance": host.start(bob)["id"], "x": -1900, "y": 10, "w": 420, "h": 500}
            host.write(bob, {"op": "lossy", "line": "PEER_POS\t" + json.dumps(pos)})
            host.until(lambda s: any(p["character"] == "bob" and p["position"]["x"] == -1900 for p in s["pets"]))
            if headless:
                host.write(anon, host.event(anon, "clicked", {"operation": "start"}))
                existing = host.child("chat")
                expect_role("anon")
            menu = click("bob")
            chat = psutil.Process(host.child("chat"))
            assert Path(chat.exe()).resolve() == chat_bin
            assert chat.ppid() == host.proc.pid and not menu.children()
            if headless:
                assert chat.pid == existing
            else:
                flags = chat.cmdline()
                assert command_arg(flags, "--character") == "bob" and "--start-private-chat" in flags
                assert command_arg(flags, "--pet-x") == "-1900"
                assert json.loads(command_arg(flags, "--group-characters")) == ["anon", "bob"]
            expect_role("bob")
            assert click("anon") == menu
            expect_role("anon")
            assert chat.is_running() and host.child("chat") == chat.pid
            assert not any("python" in child.name().lower() for child in psutil.Process(host.proc.pid).children(recursive=True))
            menu.kill()
            host.until(lambda s: not any(c["kind"] == "radial" for c in s["children"]))
            # Rust owns chat independently of the menu and its crash.
            assert host.child("chat") == chat.pid
            if headless:
                # A real settings writer can hold the same cross-process lock
                # while the chat window closes. Keep it beyond the ordinary
                # child timeout, then let the terminal geometry save finish.
                from bandori_core.config_manager import _config_file_lock
                with _config_file_lock(root / "config.json"):
                    host.call("runtime.shutdown")
                    time.sleep(1.8)
                    assert chat.is_running(), host.errors[-8:]
                host.proc.stdin.close()
        assert not chat.is_running() and not menu.is_running()
        if headless:
            saved = json.loads((root / "config.json").read_text(encoding="utf-8"))
            assert saved["chat_window_width"] > 0 and saved["chat_window_height"] > 0
    finally:
        user.SetThreadDpiAwarenessContext(win.HANDLE(previous))
