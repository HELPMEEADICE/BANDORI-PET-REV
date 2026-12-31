"""The Rust owner controls generations, even when a wizard changes selection."""
from tests.native_runtime import running


def test_main_relaunches_active_pet_when_model_message_changes_selection(tmp_path):
    with running(tmp_path, options=("--settings",)) as host:
        ui = host.child("settings")
        first = host.pet()
        assert "result" in host.managed(ui, "MODEL", "anon\tlive_default")
        assert host.pet() == first
        assert "result" in host.managed(ui, "MODEL", "anon\tcasual")
        second = host.pet()
        assert second != first
        assert host.saved()["costume"] == "casual"
        assert host.status()["pets"][0]["costume"] == "casual"
        host.until(lambda state: all(c["pid"] != first for c in state["children"]))


def test_wizard_selection_waits_for_explicit_launch(tmp_path):
    with running(tmp_path, roles=()) as host:
        ui = host.child("settings")
        assert host.status()["wizard"]
        assert "result" in host.managed(ui, "MODEL", "rana\tcasual")
        assert host.saved()["character"] == "rana"
        assert host.saved()["costume"] == "casual"
        assert not host.status()["pets"]
        assert "result" in host.managed(ui, "LAUNCH")
        assert host.pet("rana")
        assert host.status()["pets"][0]["costume"] == "casual"
