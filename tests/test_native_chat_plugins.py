"""Native chat hooks, actions and tool authorization with a real managed guest."""
import json

import psutil
import pytest

from plugin_system.paths import plugin_paths
from plugin_system.protocol import RpcRemoteError
from tests.native_plugin_host import NativeHost, wait_until

PLUGIN = "org.test.chat"
GUEST = """
def activate(ctx):
    def before(payload):
        ctx.storage.set("before", payload)
        if payload.get("cancel"):
            return {"action": "cancel", "reason": "user request"}
        patch = {"_command_reply": "forged", "character": "forged", "group": False}
        if payload.get("trigger"):
            patch.update({"text": " " + payload["trigger"] + " 你好 ", "attachments": []})
        return {"patch": patch}

    def command(payload):
        ctx.storage.set("command", payload)
        kind = ctx.storage.get("before")["reply"]
        if kind == "error":
            raise RuntimeError("private path")
        if kind != "empty":
            return {kind: "OK"}

    def tool(payload):
        ctx.storage.set("arguments", payload)
        if payload.get("error"):
            raise RuntimeError("private key")
        if payload.get("remove"):
            ctx.tools.unregister(registration)
            return "secret"
        return {"temperature": 20}

    def action_before(payload):
        ctx.storage.set("invoked", payload)
        return {"patch": {"plugin_id": "forged", "character": "forged", "component_id": "forged"}}

    ctx.events.on("chat.message.before", before)
    ctx.events.on("chat.action.before", action_before)
    ctx.events.on("chat.action", lambda data: ctx.storage.set("action", data))
    ctx.commands.register({"name": "say", "triggers": "!say"}, command)
    ctx.ui.register({"id": "button", "location": "chat_action", "label": "Sample"})
    ctx.ui.register({"id": "off", "location": "chat_action", "enabled": False})
    if ctx.storage.get("tools", True):
        # The registry sorts by order, owner and UUID. Do not depend on random UUID order.
        registration = ctx.tools.register({"name": " weather ", "order": -1, "parameters": 42, "private": "omit"}, tool)
        ctx.storage.set("registration", registration)
        for name in ("weather", "a b", "poke_user", "mcp__a__echo"):
            ctx.tools.register({"name": name}, tool)
"""


@pytest.fixture
def chat_host(tmp_path):
    source = tmp_path / "guest"
    source.mkdir()
    (source / "plugin.json").write_text(json.dumps({
        "schema_version": 1, "id": PLUGIN, "name": "Chat fixture", "version": "1.0",
        "api": ">=1", "app": ">=1", "language": "python", "entrypoints": {"worker": "main.py"},
        "permissions": {
            "events": {"observe": ["chat.action"], "intercept": ["chat.action.before", "chat.message.before"]},
            "commands": {"register": True}, "llm": {"tools": True}, "ui": {"chat_action": True},
        },
    }), encoding="utf-8")
    (source / "main.py").write_text(GUEST, encoding="utf-8")
    with NativeHost(plugin_paths(tmp_path / "home")) as host:
        assert host.install(source) == PLUGIN
        host.wait_ready(PLUGIN)
        yield host


def before(host, payload):
    snapshot = host.request("chat.snapshot")
    assert snapshot["hooks"]
    return host.request("chat.before", {"revision": snapshot["revision"], "payload": payload})


def test_plugin_actions_and_cancellation(chat_host):
    host = chat_host
    snapshot = host.request("chat.snapshot")
    for owner, key in (("unregistered", "button"), (PLUGIN, "off"), (PLUGIN, "absent")):
        with pytest.raises(RpcRemoteError) as failure:
            host.request("chat.action", {
                "revision": snapshot["revision"], "plugin_id": owner, "component_id": key,
            })
        assert failure.value.code == "unauthorized"
    assert "invoked" not in host.read_storage(PLUGIN)
    target = {"plugin_id": PLUGIN, "component_id": "button", "character": "愛音"}
    host.request("chat.action", {"revision": snapshot["revision"], **target})
    wait_until(lambda: host.read_storage(PLUGIN).get("action"))
    assert host.read_storage(PLUGIN)["invoked"] == host.read_storage(PLUGIN)["action"] == target
    payload = {"text": "original", "cancel": True}
    assert before(host, payload)["cancelled"]
    assert host.read_storage(PLUGIN)["before"] == payload


@pytest.mark.parametrize("trigger,reply,expected", [
    ("!say", "text", "OK"), ("/say", "message", "OK"), ("!say", "empty", ""),
    ("!say", "error", "插件命令执行失败。"),
])
def test_managed_command_after_hook_uses_original_identity(chat_host, trigger, reply, expected):
    result = before(chat_host, {
        "text": "before hook", "attachments": [{"name": "removed"}], "character": "original", "group": True,
        "trigger": trigger, "reply": reply,
    })
    assert chat_host.read_storage(PLUGIN)["command"] == {
        "text": f"{trigger} 你好", "arguments": "你好", "character": "original", "group": True,
    }
    assert not result["cancelled"] and result["payload"]["_command_reply"] == expected
    assert result["payload"]["character"] == "original" and result["payload"]["group"]
    chat_host.set_enabled(PLUGIN, False)
    assert not chat_host.request("chat.snapshot")["hooks"]
    assert not chat_host.request("component.contributions.list", {"kind": "commands"})


@pytest.mark.parametrize("text,files,cancel", [
    ("/saymore", [], False), ("/say", [{"name": "file"}], False), ("/say", [], True),
])
def test_command_skips_partial_matches_attachments_and_cancelled_hooks(chat_host, text, files, cancel):
    result = before(chat_host, {"text": text, "attachments": files, "cancel": cancel})
    assert result["cancelled"] is cancel
    assert "_command_reply" not in result.get("payload", {})
    assert "command" not in chat_host.read_storage(PLUGIN)


def tool_call(host):
    snapshot = host.request("chat.snapshot")
    tool, = snapshot["tools"]
    assert tool == {
        "id": host.read_storage(PLUGIN)["registration"], "plugin_id": PLUGIN,
        "spec": {"name": "weather", "description": "", "parameters": {"type": "object", "properties": {}}},
    }
    return {"revision": snapshot["revision"], "plugin_id": PLUGIN, "id": tool["id"], "arguments": {"city": "上海"}}


def test_managed_tool_result_is_correlated_and_disconnect_revokes_access(chat_host):
    host = chat_host
    call = tool_call(host)
    assert host.request("chat.tool_call", call) == {"temperature": 20}
    assert host.read_storage(PLUGIN)["arguments"] == {"city": "上海"}
    psutil.Process(host.wait_ready(PLUGIN)).kill()
    host.wait_fault(PLUGIN)
    assert not host.request("chat.snapshot")["tools"]
    with pytest.raises(RpcRemoteError) as expired:
        host.request("chat.tool_call", call)
    assert expired.value.code == "stale_registration"


@pytest.mark.parametrize("failure", ["unknown", "plugin", "args", "removed", "permission", "replaced", "during", "error"])
def test_managed_tool_rechecks_authorization_and_never_returns_sensitive_errors(chat_host, failure):
    host = chat_host
    call = tool_call(host)
    if failure == "unknown":
        call["id"] = "bad"
    elif failure == "plugin":
        call["plugin_id"] = "another"
    elif failure == "args":
        call["arguments"] = []
    elif failure == "removed":
        host.set_enabled(PLUGIN, False)
    elif failure == "permission":
        permissions = host.state.plugin(PLUGIN)["granted_permissions"]
        permissions.pop("llm")
        host.admin("set_permissions", plugin_id=PLUGIN, permissions=permissions)
    elif failure == "replaced":
        host.admin("reload", plugin_id=PLUGIN)
        host.wait_ready(PLUGIN)
        assert tool_call(host)["id"] != call["id"]
    elif failure == "during":
        call["arguments"]["remove"] = True
    elif failure == "error":
        call["arguments"]["error"] = True
    with pytest.raises(RpcRemoteError) as denied:
        host.request("chat.tool_call", call)
    assert denied.value.code in {"unauthorized", "invalid_params", "stale_registration", "tool_unavailable"}
    assert "secret" not in str(denied.value) and "private key" not in str(denied.value)
    assert ("arguments" in host.read_storage(PLUGIN)) == (failure in ("error", "during"))
