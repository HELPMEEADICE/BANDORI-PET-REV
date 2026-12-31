"""End-to-end protocol, cancellation, process ownership and cleanup."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time

import psutil
import pytest

from tests.native_runtime import Host, install, running


def test_protocol_revision_cas_deadlines_and_private_commands(tmp_path):
    with running(tmp_path / "测试 Unicode + space") as h:
        h.pet()
        for key, patch, code in (
            (5000, dict(version=3), "version"),
            (5001, dict(expires_ms=0), "timeout"),
            (5002, dict(method="settings.command"), "forbidden"),
            (5003, dict(unknown=True), "malformed"),
            (5004, dict(method="not.a.method"), "malformed"),
        ):
            h.send({"id": key, "version": 1, "method": "runtime.status", **patch})
            assert h.receive(key)["error"]["code"] == code
        h.call("runtime.subscribe", topics=["configuration.changed"])
        previous = h.call("config.get", key="fps")
        h.call("config.patch", revision=previous["revision"], changes={"fps": 75})
        stale = h.request("config.patch", revision=previous["revision"], changes={"fps": 76})
        assert h.receive(stale)["error"]["code"] == "conflict"
        assert h.saved()["fps"] == 75
        assert [e["data"]["changes"] for e in h.events] == [{"fps": 75}]
        assert "error" in h.receive(h.request("config.get", key="llm_api_key"))
        assert "error" in h.receive(h.request("update.check", channel="https://example.invalid"))
        assert h.call("update.version")["version"]
        assert h.call("diagnostics.ipc")["dropped_reliable"] == 0


def test_runtime_preconditions_cannot_override_service_metadata_or_disclose_private_fields(tmp_path):
    before = dict(last_care_at="saved", last_skip_reason="quiet", global_cooldown_minutes=10)
    with running(tmp_path, config=dict(proactive_care_policy=before, future_field="opaque")) as h:
        pet = h.pet()
        h.call("runtime.subscribe", topics=["configuration.changed"])
        h.call("config.patch", expected={"proactive_care_policy": before},
               changes={"proactive_care_policy": {"global_cooldown_minutes": 20, "last_care_at": "forged"}})
        assert h.saved()["proactive_care_policy"] == dict(before, global_cooldown_minutes=20)
        assert h.events[-1]["data"]["changes"] == {"proactive_care_policy": {"global_cooldown_minutes": 20}}
        for key, value in (("companion_paired_devices", [{"token": "hidden-device"}]),
                           ("tts_api_url", "http://localhost:18423?key=hidden-query")):
            h.call("config.patch", changes={key: value})
            assert h.events[-1]["data"]["changes"] == [key]
            assert h.receive(h.request("config.get", key=key))["error"]["code"] == "invalid_request"
        assert "error" in h.receive(h.request("config.get", key="future_field"))
        h.wait_line(pet, "control", "SETTINGS\t", count=3)
        assert not any("hidden-" in line or "opaque" in line for line in h.logs(pet, "control"))
        assert h.saved()["future_field"] == "opaque"
        next_config = h.saved()
        del next_config["future_field"]
        staged = tmp_path / "next.json"
        staged.write_text(json.dumps(next_config), encoding="utf-8")
        staged.replace(tmp_path / "config.json")
        assert json.loads(h.wait_line(pet, "control", "SETTINGS\t", count=4).partition("\t")[2]) == ["future_field"]
        h.until(lambda _: len(h.events) == 4)
        assert h.events[-1]["data"]["changes"] == ["future_field"]


def test_slow_local_llm_is_cancelled_without_starving_owner(tmp_path):
    with socket.socket() as listener, running(tmp_path) as h:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(4)
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
        job = h.request("llm.list_models", api_url=url, api_key="test-local-only")
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(4)
            data = bytearray()
            while b"\r\n\r\n" not in data:
                packet = conn.recv(4096)
                assert packet
                data.extend(packet)
            assert data.startswith(b"GET /v1/models ")
            assert h.status()["pid"] == h.proc.pid
            assert h.call("runtime.cancel", id=job) is True
            assert h.call("runtime.cancel", id=job) is False
            try:
                assert conn.recv(1) == b""
            except ConnectionResetError as e:
                assert e.errno in (54, 104, 10054)
            assert job not in h.replies


def test_single_instance_is_scoped_to_data_directory(tmp_path):
    with running(tmp_path / "first") as h:
        pid = h.pet()
        duplicate = subprocess.run(h.cmd, env=h.env, cwd=h.root, capture_output=True, timeout=4)
        assert duplicate.returncode != 0
        with running(tmp_path / "second") as other:
            assert other.pet() != pid
            assert h.pet() == pid


def test_real_startup_deadlines_reap_unregistered_windows_and_retry_only_the_pet(tmp_path):
    with running(tmp_path, options=("--settings",), plans=("pet.hang-once", "settings.hang-once")) as h:
        pet = h.child("pet", ready=False)
        settings = h.child("settings", ready=False)
        start = time.monotonic()
        assert all(not c["ready"] for c in h.status()["children"])
        deadline = start + 65
        while True:
            state = h.status()
            if not {pet, settings}.intersection(c["pid"] for c in state["children"]):
                break
            assert time.monotonic() < deadline, (state, h.errors[-4:])
            time.sleep(0.5)
        assert time.monotonic() - start >= 40
        assert not h.children[pet].is_running() and not h.children[settings].is_running()
        assert h.pet() != pet
        assert all(c["kind"] != "settings" for c in h.status()["children"])
        assert sum("component startup timed out" in m for m in h.errors) == 2
        assert h.call("settings.open")
        ui = h.child("settings")
        assert ui != settings and h.applied(ui, {"fps": 46})["accepted"]
        assert h.saved()["fps"] == 46


def test_critical_child_restart_has_a_finite_backoff(tmp_path):
    with running(tmp_path, plans=("pet.fail",)) as h:
        h.call("runtime.subscribe", topics=["process.exited"])
        h.until(lambda s: not s["children"] and len(list(h.fixture.glob("*.jsonl"))) == 4)
        assert len({json.loads(h.logs(p.stem, "start")[0])["id"] for p in h.fixture.glob("*.jsonl")}) == 4
        assert any("crash limit reached" in message for message in h.errors)
        (h.fixture / "pet.fail").unlink()
        h.call("pet.reload")
        assert h.pet()
        assert h.call("diagnostics.ipc")["event_overflow"] == 0


def test_renderer_recovery_keeps_the_leader_and_follower_slots(tmp_path):
    with running(tmp_path, roles=("anon", "rana")) as h:
        expected = ["anon", "rana"]
        previous = {name: h.pet(name) for name in expected}
        for name in ("anon", "anon", "rana"):
            pid = previous[name]
            h.write(pid, dict(op="crash"))
            h.until(lambda s: all(c["pid"] != pid for c in s["children"]))
            replacement = h.pet(name)
            assert replacement != pid
            previous[name] = replacement
            assert [p["character"] for p in h.status()["pets"]] == expected
            for index, character in enumerate(expected):
                assert h.pet(character) == previous[character]
                args = h.start(previous[character])["args"]
                assert args[args.index("--index") + 1] == str(index)


def test_unavailable_or_duplicate_model_cannot_displace_a_running_generation(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), options=("--settings",)) as h:
        previous = [h.pet(name) for name in ("anon", "rana")]
        settings = h.child("settings")
        before = h.saved()
        for models in ([dict(character="missing", costume="bad")],
                       [dict(character="anon"), dict(character="anon", costume="casual")],
                       [dict(character="rana", costume=7)]):
            key = h.request("config.patch", changes=dict(models=models, fps=54))
            assert h.receive(key)["error"]["code"] == "invalid_request"
            assert not h.applied(settings, dict(models=models))["accepted"]
            assert h.saved() == before
        manifest = tmp_path / "models" / "rana" / "live_default" / "example.model3.json"
        previous_bytes = manifest.read_bytes()
        manifest.unlink()
        assert "error" in h.receive(h.request("pet.reload"))
        assert [h.pet(name) for name in ("anon", "rana")] == previous
        manifest.write_bytes(previous_bytes)
        assert h.call("pet.reload")
        assert all(h.pet(name) != p for name, p in zip(("anon", "rana"), previous))


def test_failed_renderer_spawn_keeps_old_process_routes_until_retry(tmp_path, monkeypatch):
    from tests.native_runtime import EXT, executable

    root = install(tmp_path, roles=("anon", "rana"), dev=True, missing=("bandori-pet-native",))
    target = root / "build"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    # The dev target is valid when the host starts. Drop a broken local
    # override into the disposable installation for the next real spawn.
    packed = root / ("bandori-pet-native" + EXT)
    built = target / "debug" / packed.name
    built.parent.mkdir(parents=True)
    shutil.copy2(executable("examples/runtime_peer"), built)
    h = Host(root)
    try:
        first = [h.pet(name) for name in ("anon", "rana")]
        packed.write_bytes(b"invalid binary")
        snapshot = h.saved()
        assert "error" in h.receive(h.request("models.switch", character="arisa", costume="casual"))
        assert h.saved() == snapshot
        assert "error" in h.receive(h.request("config.patch", changes={"fps": 77, "vsync": False}))
        assert h.saved() == snapshot
        assert "error" in h.receive(h.request("pet.reload"))
        assert [h.pet(name) for name in ("anon", "rana")] == first
        assert all(not c["retired"] for c in h.status()["children"])
        h.call("pet.control", character="anon", command="status")
        assert '"command":"status"' in h.wait_line(first[0], "control", "NATIVE_CONTROL\t")
        packed.unlink()
        h.call("pet.reload")
        assert all(h.pet(name) != pid for name, pid in zip(("anon", "rana"), first))
    finally:
        h.stop()


def test_reopening_settings_disconnects_old_private_channel(tmp_path):
    with running(tmp_path, options=("--settings",)) as h:
        pet = h.pet()
        first = h.child("settings")
        h.write(first, dict(op="crash"))
        h.until(lambda s: all(c["pid"] != first for c in s["children"]))
        h.call("settings.open")
        second = h.child("settings")
        assert h.start(second)["id"] != h.start(first)["id"]
        h.write(second, 'RUNTIME\t{"version":1,"id":9000,"method":"runtime.shutdown"}')
        h.until(lambda _: any("forbidden" in line for line in h.logs(second, "stdin")))
        assert h.applied(second, {"fps": 79})["accepted"]
        assert h.pet() == pet and not h.children[first].is_running()


def test_concurrent_clients_keep_independent_sessions(tmp_path):
    def task(index):
        with running(tmp_path / str(index), session="test-shared") as h:
            pid = h.pet()
            args = h.start(pid)["args"]
            paths = [Path(args[args.index(flag)+1]) for flag in
                     ("--inbound", "--reliable-inbound", "--control", "--broadcast")]
            assert all(p.exists() for p in paths)
            return paths
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(task, (0, 1))
    assert set(a).isdisjoint(b)
    assert all(not p.exists() for p in a + b)


def test_abrupt_host_loss_reaps_peers_and_releases_instance(tmp_path):
    root = install(tmp_path / "crash")
    h = Host(root, options=("--chat", "--settings"))
    try:
        pet = h.pet()
        h.child("settings")
        h.child("chat")
        args = h.start(pet)["args"]
        mappings = [Path(args[args.index(flag)+1]) for flag in
                    ("--inbound", "--reliable-inbound", "--control", "--broadcast")]
        h.proc.kill()
        assert h.proc.wait(4) != 0
        gone, alive = psutil.wait_procs(list(h.children.values()), timeout=4)
        assert not alive and len(gone) == 3
        if os.name == "nt":
            deadline = time.monotonic()+2
            while any(p.exists() for p in mappings) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not any(p.exists() for p in mappings)
    finally:
        h.expected_exit = h.proc.poll() or 0
        h.stop()
    fresh = Host(root)
    try:
        assert fresh.pet() != pet
        assert fresh.call("diagnostics.ipc")["read_errors"] == 0
    finally:
        fresh.stop()


@pytest.mark.parametrize("wire", [["alarms"], {"alarms": [{"text": "forged"}]}])
def test_chat_notification_only_reloads_committed_state_and_never_discloses_description(tmp_path, wire):
    with running(tmp_path, roles=("anon", "rana")) as h:
        pet = h.pet()
        observer = h.pet("rana")
        h.call("runtime.subscribe", topics=["configuration.changed"])
        saved = h.saved()
        saved["alarms"] = [{"text": "local only", "enabled": False}]
        fresh = tmp_path / "before-notification.json"
        fresh.write_text(json.dumps(saved), encoding="utf-8")
        fresh.replace(tmp_path / "config.json")
        h.write(pet, "SETTINGS\t" + json.dumps(wire))
        h.until(lambda _: bool(h.events))
        assert h.events[0]["data"]["changes"] == ["alarms"]
        assert h.saved()["alarms"] == saved["alarms"]
        assert "error" in h.receive(h.request("config.get", key="alarms"))
        assert json.loads(h.wait_line(observer, "control", "SETTINGS\t").split("\t", 1)[1]) == ["alarms"]
        assert not any("local only" in m for m in h.logs(observer, "control"))


@pytest.mark.parametrize("requester", ["diagnostic", "settings"])
def test_restart_hands_off_without_inheriting_pipes_or_one_shot_windows(tmp_path, requester):
    """Restart an installed host, observe a new process tree and close it via its new owner."""
    from tests.native_runtime import executable

    root = install(tmp_path / "重启 controller + space")
    first = Host(root, options=("--chat", "--settings", "--debug"), session="explicit-old-session")
    replacement = None
    old_ids = set()

    def new_child(kind):
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            for record in first.fixture.glob("*.jsonl"):
                pid = int(record.stem)
                if pid in old_ids:
                    continue
                starts = first.logs(pid, "start")
                if starts and json.loads(starts[0])["kind"] == kind and first.logs(pid, "attached"):
                    return pid, json.loads(starts[0])
            time.sleep(.025)
        raise AssertionError(f"restart did not launch {kind}")

    try:
        first.pet()
        settings = first.child("settings")
        first.child("chat")
        old_ids.update(first.children)
        first.call("config.patch", changes={"fps": 53})
        if requester == "diagnostic":
            assert first.call("runtime.restart") is True
        else:
            first.write(settings, 'RUNTIME' + '\t' + json.dumps(
                dict(version=1, id=700, method="runtime.restart", params={})))
        assert first.proc.wait(timeout=8) == 0
        pet, start = new_child("pet")
        replacement = psutil.Process(int(start["owner"]))
        first.reader.join(2)
        first.logger.join(2)
        assert not first.reader.is_alive() and not first.logger.is_alive()
        assert not any(p.is_running() for p in first.children.values())
        assert replacement.pid != first.proc.pid
        assert executable("BandoriPet").samefile(replacement.exe())
        assert psutil.Process(pet).ppid() == replacement.pid
        args = replacement.cmdline()[1:]
        assert "--safe-mode" in args and "--no-tray" in args and "--debug" in args
        assert not set(args).intersection({"--chat", "--stdio", "--settings"})
        assert Path(args[args.index("--root") + 1]).samefile(root)
        assert Path(args[args.index("--data-dir") + 1]).samefile(root)
        assert first.saved()["fps"] == 53
        renderer_args = start["args"]
        restart_exe, restart_args = json.loads(renderer_args[renderer_args.index("--restart-command") + 1])
        assert Path(restart_exe).samefile(replacement.exe()) and restart_args == args
        current, = root.glob("bandori-ipc-*/*.session")
        assert current.read_text(encoding="utf-8") != "explicit-old-session"
        assert {p.pid for p in replacement.children()} == {pet}
        if requester == "settings":
            frames = [json.loads(msg.partition("\t")[2]) for msg in first.recorded(settings, "stdin", "RUNTIME\t")]
            assert [m["result"] for m in frames if m.get("id") == 700] == [True]
        first.write(pet, "OPEN_SETTINGS")
        new_settings, info = new_child("settings")
        assert int(info["owner"]) == replacement.pid
        first.write(new_settings, "EXIT")
        assert replacement.wait(9) in (0, None)
        assert not any(psutil.pid_exists(pid) for pid in (new_settings, pet))
        assert not list(root.rglob("*.shm")) and not list(root.rglob("*.session"))
    finally:
        try:
            # Only the replacement belonging to this temporary installation.
            if replacement is not None and replacement.is_running():
                if executable("BandoriPet").samefile(replacement.exe()) and str(root) in replacement.cmdline():
                    replacement.kill()
                    replacement.wait(5)
        finally:
            first.stop()
