"""Configuration durability and generation changes in the Rust owner."""
import json
import time

import pytest

from tests.native_runtime import running


ORIGINAL = dict(character="anon", costume="live_default", path="one")


def operation(importing):
    stamp = time.perf_counter_ns()
    return f"import:{stamp}:test" if importing else str(stamp)


def submit_legacy(h, ui, patch, importing):
    op = operation(importing)
    data = dict(patch, screen_settings_operation=op, llm_custom_system_prompt="import-only")
    h.write(ui, "SETTINGS\t" + json.dumps(data))
    def receipts():
        return [json.loads(line.partition("\t")[2]) for line in h.recorded(ui, "stdin", "SCREEN_SETTINGS_ACK\t")]
    h.until(lambda _: any(item["operation"] == op for item in receipts()))
    return next(item["accepted"] for item in receipts() if item["operation"] == op)


@pytest.mark.parametrize("importing", [False, True], ids=["apply", "import"])
@pytest.mark.parametrize("change,active,expected", [
    ({"models": [dict(ORIGINAL, window_x=12)]}, True, False),
    ({"models": [dict(ORIGINAL, pet_mode="pixel")]}, True, False),
    ({"models": [dict(ORIGINAL, path="two")]}, True, True),
    ({"character": "rana", "costume": "live_default"}, True, True),
    ({"vsync": False}, True, True),
    ({"vsync": False}, False, False),
])
def test_owner_relaunches_only_for_committed_runtime_change(tmp_path, importing, change, active, expected):
    cfg = {"models": [ORIGINAL] if active else [], "vsync": True}
    with running(tmp_path, config=cfg, roles=("anon",) if active else (), options=("--settings",)) as h:
        ui = h.child("settings")
        before = h.pet() if active else None
        h.call("runtime.subscribe", topics=["process.exited"])
        path = tmp_path / "config.json"
        saved = path.read_bytes()
        path.write_bytes(b"[]")
        assert not submit_legacy(h, ui, change, importing)
        assert path.read_bytes() == b"[]"
        assert before == (h.pet() if active else None)
        path.write_bytes(saved)
        assert submit_legacy(h, ui, change, importing)
        final = h.pet() if active else None
        assert (before != final) == expected
        assert submit_legacy(h, ui, change, importing)
        if active:
            assert h.pet() == final
        else:
            assert h.status()["pets"] == []
        h.until(lambda s: not any(c["retired"] for c in s["children"]))
        assert len([e for e in h.events if e["data"]["kind"] == "pet"]) == int(expected)
        assert (h.saved().get("llm_custom_system_prompt") == "import-only") == importing
        assert all(h.saved()[k] == v for k, v in change.items())
        assert all("import-only" not in line for line in h.logs(ui, "control"))


def test_theme_persists_before_broadcast_and_failed_update_is_not_published(tmp_path):
    with running(tmp_path, config={"revue_theme": False}, options=("--settings",)) as h:
        ui, pet = h.child("settings"), h.pet()
        path = tmp_path / "config.json"
        h.call("runtime.subscribe", topics=["configuration.changed"])
        assert h.applied(ui, {"revue_theme": True})["accepted"]
        assert h.saved()["revue_theme"] is True
        initial = h.events.copy()
        assert initial[0]["data"]["changes"] == {"revue_theme": True}
        committed = path.read_bytes()
        assert not h.applied(ui, {"revue_theme": 1, "vsync": False})["accepted"]
        assert path.read_bytes() == committed
        path.write_bytes(b"[]")
        assert not h.applied(ui, {"revue_theme": False})["accepted"]
        assert h.call("config.get", key="revue_theme")["value"] is True
        assert path.read_bytes() == b"[]" and h.events == initial
        path.write_bytes(committed)
        assert h.applied(ui, {"revue_theme": False, "fps": 60})["accepted"]
        assert h.events[-1]["data"]["changes"] == {"revue_theme": False, "fps": 60}
        assert h.pet() == pet and h.saved()["fps"] == 60


@pytest.mark.parametrize("quit_during_restart", [False, True], ids=["old-exits-first", "quit-new-exits-first"])
def test_import_restart_keeps_both_generations_until_actual_exit(tmp_path, quit_during_restart):
    with running(tmp_path, options=("--settings",), plans=("pet.slow",)) as h:
        old, ui = h.pet(), h.child("settings")
        h.call("runtime.subscribe", topics=["process.exited"])
        assert h.applied(ui, {"vsync": False}, operation=operation(True))["accepted"]
        new = h.pet()
        assert old != new and h.children[old].is_running()
        running_pets = [p for p in h.status()["children"] if p["kind"] == "pet"]
        assert {c["pid"]: c["retired"] for c in running_pets} == {old: True, new: False}
        if quit_during_restart:
            h.write(new, dict(op="exit"))
            h.until(lambda _: any(m["data"]["pid"] == new for m in h.events))
            assert h.children[old].is_running()
            h.call("runtime.shutdown")
            h.proc.stdin.close()
        else:
            h.until(lambda _: any(m["data"]["pid"] == old for m in h.events))
            assert h.pet() == new and h.children[new].is_running()
    for pid in (old, new):
        assert not h.children[pid].is_running()
        assert sum(f"pid={pid} " in line and "reaped" in line for line in h.errors) == 1


def test_opening_settings_does_not_rescan_models_in_the_main_process(tmp_path):
    with running(tmp_path) as h:
        pet = h.pet()
        catalog = h.call("models.list")
        (tmp_path / "models/rana/live_default/example.model3.json").unlink()
        h.call("settings.open")
        start = h.start(h.child("settings"))
        assert start["args"][start["args"].index("--first-run-wizard")+1] == "0"
        assert h.call("models.list") == catalog and h.pet() == pet


@pytest.mark.parametrize("legacy_lane", [True, False], ids=["public-stale", "private-disconnected"])
def test_replaced_settings_cannot_commit_or_relaunch_via_either_transport(tmp_path, legacy_lane):
    with running(tmp_path, options=("--settings",)) as h:
        old = h.child("settings")
        address = h.start(old)["id"]
        h.call("settings.close")
        h.until(lambda s: all(c["pid"] != old for c in s["children"]))
        h.call("settings.open")
        current = h.child("settings")
        assert current != old and h.start(current)["id"] != address
        if legacy_lane:
            h.write(current, *[dict(op="shared", sender=address, line=msg) for msg in
                              ['SETTINGS\t{"language":"ja"}', "MODEL\trana\tcasual", "LAUNCH", "EXIT"]])
        else:
            assert h.children[old].is_running() is False
            assert h.logs(old, "done") == ["settings"]
            # Forwarding a retired sender's command through the diagnostic
            # pipe cannot act on behalf of the current private UI.
            forbidden = h.request("settings.command", command="SETTINGS", body='{"language":"ja"}', peer=address)
            assert h.receive(forbidden)["error"]["code"] == "forbidden"
        assert h.applied(current, {"language": "en"})["accepted"]
        assert "result" in h.managed(current, "MODEL", "arisa\tcasual")
        h.pet("arisa")
        assert h.saved()["language"] == "en" and h.saved()["character"] == "arisa"


@pytest.mark.parametrize("launch,nested", [(True, False), (True, True), (False, False)],
                         ids=["tail-launch", "finished-inside-dispatch", "abandoned-wizard"])
def test_finished_first_run_drains_published_tail_before_exit_decision(tmp_path, launch, nested):
    with running(tmp_path, roles=()) as h:
        ui = h.child("settings")
        assert h.status()["wizard"] is True
        frames = ["MODEL\trana\tcasual"]
        if nested:
            frames.append("SCREEN_SETTINGS_QUERY\tstatus")
        if launch:
            frames.append("LAUNCH")
        h.write(ui, *frames, dict(op="exit"))
        if launch:
            assert h.pet("rana")
            h.until(lambda s: not s["wizard"])
            assert h.status()["pets"][0]["costume"] == "casual"
        else:
            assert h.proc.wait(5) == 0
        assert h.saved()["character"] == "rana" and h.saved()["costume"] == "casual"
