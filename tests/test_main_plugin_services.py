"""The service host keeps permission checks in PluginSupervisor."""
from unittest.mock import Mock

import pytest

from plugin_system.main_services import register_main_services, shutdown_plugins
from plugin_system.redaction import SECRET_MARKER_KEY


@pytest.fixture()
def services():
    supervisor, cfg, controller = Mock(), Mock(), Mock()
    handlers = {}
    permissions = {}

    def register(name, handler, permission=None):
        handlers[name] = handler
        permissions[name] = permission

    supervisor.register_service.side_effect = register
    register_main_services(supervisor, cfg, controller, {}, safe_mode=True)
    assert permissions == {
        "app.info": None, "config.get": "config.read", "config.set": "config.write",
        "windows.open_chat": "chat.window", "windows.open_settings": "ui.settings",
        "pet.reload": "pet.control", "models.list": "models.read", "ipc.broadcast": "ipc.raw",
        "reminders.reload": "reminders.write", "app.quit": "app.quit",
    }
    return supervisor, cfg, controller, handlers


def test_runtime_operations_keep_limits_and_safe_mode(services):
    _, _, controller, handlers = services
    assert handlers["app.info"](None)["safe_mode"] is True
    assert handlers["reminders.reload"](None) is False
    handlers["ipc.broadcast"]({"line": "x" * 70000})
    controller.call.assert_called_once_with("broadcast_ipc", "x" * 65535)


def test_secret_key_and_value_never_follow_event_patches(services):
    supervisor, cfg, _, handlers = services
    supervisor.dispatch_event.return_value = {"payload": {"key": "theme", "value": "other"}}
    assert handlers["config.set"]({"key": "api_key", "value": "original"}) == {"ok": True}
    supervisor.dispatch_event.assert_called_once_with(
        "config.write.before", {"key": "api_key", "value": {SECRET_MARKER_KEY: True}}
    )
    cfg.set.assert_called_once_with("api_key", "original")
    supervisor.notify_event.assert_called_once_with("config.written", {"key": "api_key", "saved": True})


def test_secret_redirect_and_cancelled_or_invalid_writes(services):
    supervisor, cfg, _, handlers = services
    write = handlers["config.set"]
    with pytest.raises(ValueError):
        write(None)
    supervisor.dispatch_event.return_value = {"cancelled": True, "reason": "blocked"}
    assert write({"key": "theme"}) == {"ok": False, "cancelled": True, "reason": "blocked"}
    cfg.load.assert_not_called()
    cfg.save.assert_not_called()
    supervisor.notify_event.assert_not_called()
    supervisor.dispatch_event.return_value = {"payload": {"key": "api_key", "value": "dark"}}
    cfg.save.return_value = False
    assert write({"key": "theme"}) == {"ok": False}
    cfg.set.assert_called_once_with("theme", "dark")


@pytest.mark.parametrize("source", ["event", "journal"])
def test_shutdown_releases_both_runtimes_on_error(source):
    supervisor, native = Mock(), Mock()
    (supervisor.notify_event if source == "event" else native.close).side_effect = OSError(source)
    with pytest.raises(OSError, match=source):
        shutdown_plugins(supervisor, native)
    native.close.assert_called_once_with()
    supervisor.close.assert_called_once_with()
