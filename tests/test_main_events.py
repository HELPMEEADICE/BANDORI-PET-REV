from types import SimpleNamespace
from unittest.mock import Mock, call

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

from bandori_core.main_events import BusinessEvents
from bandori_core.pet_processes import PetProcesses


def test_only_active_instances_can_emit_events_and_a_bad_handler_does_not_drop_settings(caplog):
    app = QApplication.instance() or QApplication([])
    ipc, ingress, services = Mock(), Mock(), Mock()
    pets = PetProcesses(".", None, ipc, ingress, services, None, {}, {})
    for instance in ("a", "b"):
        process = QProcess(app)
        process.setProperty("pet_instance", instance)
        pets.current.append(process)
    ipc.drain.return_value = [
        ("retired", 'NATIVE_EVENT\t{"instance":"b"}'),
        ("a", 'NATIVE_EVENT\t{"instance":"b"}'),
        ("a", "NATIVE_EVENT\tinvalid"),
        ("b", 'NATIVE_EVENT\t{}'),
        ("ui", "SETTINGS\t{}"),
        ("ui", "LAUNCH"),
        ("ui", "SETTINGS_DRAINED"),
    ]
    business = BusinessEvents(ipc, ingress, services, pets, {}, None, None)
    assert business.dispatch()
    assert services.mock_calls == [call.handle_event({"instance": "a"}), call.handle_event({"instance": "b"})]
    assert "IPC business handler failed for NATIVE_EVENT" in caplog.text
    assert ingress.mock_calls == [
        call.receive("SETTINGS\t{}", "ui"), call.receive("LAUNCH", "ui"), call.drained("ui")
    ]
    for process in pets.current:
        process.deleteLater()


def test_nested_replacement_stops_launching_the_superseded_generation():
    children = SimpleNamespace(shutting_down=False, retire=Mock())
    pets = PetProcesses(".", children, Mock(), Mock(), Mock(), None, {}, {})
    launched = []

    def launch(model, index):
        launched.append(model)
        if model == "first":
            pets.replace(["current"])

    pets._launch = launch
    pets.replace(["first", "stale"])
    assert launched == ["first", "current"]


def test_fallback_manifest_is_resolved_once_and_not_cached_across_rescans():
    manager = Mock()
    manager.get_model_json_path.side_effect = ["one", "two", ""]
    pets = PetProcesses(".", None, None, None, None, manager, {}, {"char": "a", "costume": "live"})
    assert pets.configured_models()[0]["path"] == "one"
    assert pets.configured_models()[0]["path"] == "two"
    assert pets.configured_models() == []
    assert manager.get_model_json_path.call_count == 3
