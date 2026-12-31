import json

from tests.native_runtime import running


def test_only_active_instances_can_emit_events_and_a_bad_handler_does_not_drop_settings(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), options=("--settings",)) as h:
        a, b, ui = h.pet(), h.pet("rana"), h.child("settings")
        h.call("runtime.subscribe", topics=["pet.event", "configuration.changed"])
        first = h.event(a, "clicked", {"marker": 1})
        old = h.event(a, "clicked", {"marker": 2}, instance=f"native-pet-{b}")
        omitted = json.loads(h.event(b, "clicked", {"marker": 3}).split("\t")[1])
        del omitted["instance"]
        h.write(a, dict(sender="retired", line=first), old, "NATIVE_EVENT\tinvalid", first)
        h.write(b, "NATIVE_EVENT\t" + json.dumps(omitted))
        assert h.applied(ui, {"fps": 47})["accepted"]
        h.until(lambda _: len([m for m in h.events if m["event"] == "pet.event"]) >= 2)
        events = [m["data"] for m in h.events if m["event"] == "pet.event"]
        assert sorted((p["data"]["marker"], p["instance"]) for p in events) == [
            (1, f"native-pet-{a}"), (3, f"native-pet-{b}")]
        assert h.saved()["fps"] == 47
        assert h.call("diagnostics.ipc")["rejected"] >= 3


def test_nested_replacement_stops_launching_the_superseded_generation(tmp_path):
    with running(tmp_path, roles=("anon", "rana"), plans=("pet.slow",)) as h:
        old = h.pet()
        h.pet("rana")
        h.write(old, dict(op="crash"))
        h.until(lambda s: all(p["character"] != "anon" for p in s["pets"]))
        # A replacement while crash recovery is queued invalidates all previous retries.
        ids = [h.request("config.patch", changes={"character": c, "models": [
            {"character": c, "costume": "live_default"}]}) for c in ("anon", "arisa")]
        for key in ids:
            assert "result" in h.receive(key)
        current = h.pet("arisa")
        final = h.until(lambda s: len(s["children"]) == 1)
        assert [p["character"] for p in final["pets"]] == ["arisa"]
        assert final["children"][0]["pid"] == current
        assert not h.children[old].is_running()


def test_fallback_manifest_is_resolved_once_and_not_cached_across_rescans(tmp_path):
    with running(tmp_path, config={"models": []}) as h:
        old = h.pet()
        path = tmp_path / "models/anon/live_default/example.model3.json"
        renamed = path.with_name("new.model3.json")
        assert str(path.resolve()) in h.start(old)["args"]
        path.rename(renamed)
        h.call("pet.reload")
        new = h.pet()
        assert new != old and str(renamed.resolve()) in h.start(new)["args"]
        renamed.unlink()
        h.call("pet.reload")
        assert h.until(lambda s: not s["children"])["pets"] == []
        assert "live_default" not in h.call("models.list")["anon"]
