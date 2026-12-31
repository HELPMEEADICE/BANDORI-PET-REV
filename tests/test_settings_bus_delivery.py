"""Settings delivery through the authenticated owner and its real return pipe."""
import json

from tests.native_settings import settings_runtime as settings_runtime


def test_publish_settings_returns_transport_result(settings_runtime):
    from tests.test_config_save_result import _block_config_replace

    session = settings_runtime
    before = session.path.read_bytes()
    with _block_config_replace(session.path):
        assert not session.submit({"fps": 60, "screen_settings_operation": "failure"})
    assert session.path.read_bytes() == before
    assert not json.loads(session.query("failure").partition("\t")[2])["accepted"]
    assert session.submit({"fps": 60, "screen_settings_operation": "retry"})
    assert json.loads(session.query("retry").partition("\t")[2])["accepted"]
    assert session.value("fps") == session.host.saved()["fps"] == 60


def test_publish_settings_rejects_non_dict(settings_runtime):
    session = settings_runtime
    before = session.path.read_bytes()
    assert not session.submit([])
    assert not session.latest_settings_line and session.path.read_bytes() == before


def test_oversize_setting_sends_only_keys_and_replays_without_data_loss(settings_runtime):
    session = settings_runtime
    value = "示例" * 16000
    assert session.submit({"user_name": value})
    assert session.host.saved()["user_name"] == session.value("user_name") == value
    assert json.loads(session.replay().partition("\t")[2]) == ["user_name"]
    assert not session.host.call("diagnostics.ipc")["publish_errors"]
