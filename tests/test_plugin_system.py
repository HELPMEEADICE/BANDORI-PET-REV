import json
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel

from plugin_system.installer import PluginInstaller
from plugin_system.models import PluginError, PluginManifest, SignatureInfo
from plugin_system.paths import PluginStateStore, plugin_paths
from plugin_system.protocol import FrameDecoder, RpcRemoteError, encode_message, request_message
from plugin_system.registry import ContributionRegistry, PluginEventBus, PluginServiceRegistry
from plugin_system.scanner import scan_plugin_directory, sha256_directory
from plugin_system.redaction import redact_secrets, restore_secrets
from plugin_system.signing import build_signed_files_document
from plugin_system.bridge import PluginComponentBridge
from plugin_system.native import NativePluginLoader
from plugin_system.sdk import PluginContext
from tests.native_plugin_host import NativeHost, wait_until


def manifest(version="1.0.0", **overrides):
    value = {
        "schema_version": 1,
        "id": "com.example.test",
        "name": "Test Plugin",
        "version": version,
        "api": ">=1.0,<2.0",
        "app": ">=3.1.4,<4.0",
        "language": "python",
        "execution": "managed",
        "entrypoints": {"worker": "main.py"},
        "permissions": {},
        "platforms": ["windows", "macos", "linux"],
    }
    value.update(overrides)
    return value


def write_plugin(root: Path, value: dict, source="def activate(ctx):\n    ctx.storage.set('started', True)\n"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(json.dumps(value), encoding="utf-8")
    entry = next(iter(value["entrypoints"].values()))
    (root / entry).write_text(source, encoding="utf-8")


ID = "com.example.test"
MAX_STORAGE_BYTES = 1024 * 1024

class PluginSystemTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_storage_initialization_and_normal_operations(self):
        for initial in (None, b"{}", b"\xef\xbb\xbf{}"):
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as directory:
                with NativeHost(plugin_paths(directory)) as host, host.settings_transport(ID) as transport:
                    path = host.storage_path(ID)
                    if initial is not None:
                        path.parent.mkdir(parents=True)
                        path.write_bytes(initial)
                    storage = PluginContext(ID, transport).storage
                    self.assertEqual("fallback", storage.get("missing", "fallback"))
                    self.assertEqual([], storage.keys())
                    if initial is None:
                        self.assertFalse(path.exists())
                    storage.set("key", {"value": 42})
                    self.assertEqual({"value": 42}, storage.get("key"))
                    self.assertEqual(["key"], storage.keys())
                    storage.delete("key")
                    storage.delete("missing")
                    self.assertEqual({}, json.loads(path.read_bytes()))

    def test_storage_corruption_rejects_all_operations_without_changing_bytes(self):
        with tempfile.TemporaryDirectory() as directory, NativeHost(plugin_paths(directory)) as host:
            with host.settings_transport(ID) as transport:
                path = host.storage_path(ID)
                path.parent.mkdir(parents=True)
                storage = PluginContext(ID, transport).storage
                for original in (b'', b'{"secret":', b'\xff', b'[]', b'"secret"', b'42', b'null', b'true'):
                    path.write_bytes(original)
                    for operation in (lambda: storage.get("key", "fallback"), lambda: storage.set("key", 1),
                                      lambda: storage.delete("key"), storage.keys):
                        with self.subTest(original=original, operation=operation), self.assertRaises(RpcRemoteError) as caught:
                            operation()
                        self.assertEqual("storage_corrupt", caught.exception.code)
                        self.assertNotIn("secret", str(caught.exception))
                        self.assertEqual(original, path.read_bytes())
                    self.assertEqual([path], list(path.parent.iterdir()))

    def test_storage_read_errors_do_not_initialize_or_overwrite(self):
        with tempfile.TemporaryDirectory() as directory, NativeHost(plugin_paths(directory)) as host:
            with host.settings_transport(ID) as transport:
                path = host.storage_path(ID)
                path.mkdir(parents=True)
                sentinel = path / "sentinel"
                sentinel.write_bytes(b"keep")
                for method in ("get", "set", "delete", "keys"):
                    with self.subTest(method=method), self.assertRaises(RpcRemoteError) as caught:
                        transport.call("storage." + method, {"key": "key", "value": 1})
                    self.assertEqual("storage_read_error", caught.exception.code)
                    self.assertEqual(b"keep", sentinel.read_bytes())

    def test_storage_write_limit_and_atomic_write_failures_preserve_original(self):
        with tempfile.TemporaryDirectory() as directory, NativeHost(plugin_paths(directory)) as host:
            with host.settings_transport(ID) as transport:
                path = host.storage_path(ID)
                path.parent.mkdir(parents=True)
                original = b'{"key": "old"}'
                path.write_bytes(original)
                storage = PluginContext(ID, transport).storage
                with self.assertRaises(RpcRemoteError) as caught:
                    storage.set("key", "x" * MAX_STORAGE_BYTES)
                self.assertEqual("storage_limit", caught.exception.code)
                self.assertEqual(original, path.read_bytes())
                if os.name == "nt":
                    with path.open("rb"), self.assertRaises(RpcRemoteError) as failed:
                        storage.set("key", "new")
                    self.assertEqual("storage_write_error", failed.exception.code)
                    self.assertIsInstance(failed.exception.data["errno"], int)
                    self.assertEqual(original, path.read_bytes())
                    self.assertEqual([path], list(path.parent.iterdir()))
                overhead = len(json.dumps({"key": ""}, ensure_ascii=False, indent=2).encode("utf-8"))
                storage.set("key", "x" * (MAX_STORAGE_BYTES - overhead))
                self.assertEqual(MAX_STORAGE_BYTES, len(path.read_bytes()))

    def test_uninstall_preserves_corrupt_storage_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root / "plugin", manifest())
            with NativeHost(plugin_paths(root / "home")) as host:
                host.install(root / "plugin", enable=False)
                path = host.storage_path(ID)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"corrupt")
                host.admin("uninstall", plugin_id=ID)
                self.assertEqual(b"corrupt", path.read_bytes())

    def test_storage_errors_cross_rpc_and_managed_python_and_lua_sdk(self):
        for language in ("python", "lua"):
            with self.subTest(language=language), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                entry = "main.py" if language == "python" else "main.lua"
                value = manifest(language=language, entrypoints={"worker": entry})
                source = ("""
def activate(ctx):
    try:
        ctx.storage.get("key", "fallback")
    except Exception as exc:
        assert exc.code == "storage_corrupt"
        assert "secret" not in str(exc)
    else:
        raise RuntimeError("Corrupt plugin storage was accepted")
""" if language == "python" else """
return {activate=function(ctx)
    local ok, err = pcall(ctx.storage.get, "key", "fallback")
    assert(not ok)
    assert(tostring(err) == "Plugin storage is not a valid JSON object")
end}
""")
                write_plugin(root / language, value, source)
                with NativeHost(plugin_paths(root / "home")) as host:
                    path = host.storage_path(ID)
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b'{"secret":')
                    host.install(root / language)
                    host.wait_ready(ID)
                    self.assertEqual(b'{"secret":', path.read_bytes())
                    self.assertFalse(host.history("plugin.fault"))

    def test_manifest_rejects_native_lua(self):
        raw = manifest(language="lua", execution="native", entrypoints={"pet": "main.lua"})
        with self.assertRaises(PluginError):
            PluginManifest.from_dict(raw)

    def test_frame_decoder_handles_partial_frames_and_limits(self):
        frame = encode_message(request_message("ping", {"value": 1}, "abc"))
        decoder = FrameDecoder()
        self.assertEqual([], decoder.feed(frame[:3]))
        decoded = decoder.feed(frame[3:])
        self.assertEqual("ping", decoded[0]["method"])
        with self.assertRaises(Exception):
            FrameDecoder(max_message_bytes=4).feed(frame)

    def test_frame_decoder_rejects_malformed_message_schema_and_nonfinite_json(self):
        missing_id = json.dumps({
            "v": 1, "kind": "request", "method": "ping", "params": {},
        }).encode("utf-8")
        with self.assertRaises(Exception):
            FrameDecoder().feed(struct.pack(">I", len(missing_id)) + missing_id)
        nonfinite = b'{"v":1,"kind":"event","method":"ping","params":{"x":NaN}}'
        with self.assertRaises(Exception):
            FrameDecoder().feed(struct.pack(">I", len(nonfinite)) + nonfinite)

    def test_event_order_patch_and_cancel(self):
        bus = PluginEventBus()
        calls = []
        bus.subscribe("z.plugin", "z", "chat.message.before", 10, lambda payload: (
            calls.append("z") or {"patch": {"text": payload["text"] + "z"}}
        ))
        bus.subscribe("a.plugin", "a", "chat.message.before", 10, lambda payload: (
            calls.append("a") or {"action": "cancel", "reason": "blocked"}
        ))
        result = bus.dispatch("chat.message.before", {"text": "x"})
        self.assertEqual(["a"], calls)
        self.assertTrue(result["cancelled"])

    def test_event_subscription_ids_are_namespaced_per_plugin(self):
        bus = PluginEventBus()
        calls = []
        bus.subscribe("a.plugin", "same", "app.started", 0, lambda _payload: calls.append("a"))
        bus.subscribe("b.plugin", "same", "app.started", 0, lambda _payload: calls.append("b"))
        bus.dispatch("app.started", {})
        self.assertEqual(["a", "b"], calls)

    def test_scanner_blocks_managed_dynamic_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest()
            write_plugin(root, value, "def activate(ctx):\n    eval('1 + 1')\n")
            parsed = PluginManifest.from_dict(value)
            report = scan_plugin_directory(
                root, parsed, package_sha256=sha256_directory(root)
            )
            self.assertTrue(report.blocked)
            finding = next(item for item in report.findings if item.rule == "PY_DYNAMIC_EXEC")
            self.assertEqual(2, finding.line)

    def test_installer_rejects_traversal_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = plugin_paths(root / "home")
            installer = PluginInstaller(paths, PluginStateStore(paths))
            bad = root / "bad.bdplugin"
            with zipfile.ZipFile(bad, "w") as archive:
                archive.writestr("plugin.json", json.dumps(manifest()))
                archive.writestr("../escape.py", "pass")
            with self.assertRaises(PluginError):
                installer.stage_local(bad)

            first = root / "first"
            write_plugin(first, manifest("1.0.0", permissions={"config": {"read": True}}))
            preview = installer.stage_local(first)
            installer.commit(preview, enable=False)
            second = root / "second"
            write_plugin(second, manifest("1.1.0", permissions={"pet": {"control": True}}))
            installer.commit(installer.stage_local(second), enable=False)
            rolled_back = installer.rollback("com.example.test")
            self.assertEqual("1.0.0", rolled_back["active_version"])
            self.assertEqual({"config": {"read": True}}, rolled_back["granted_permissions"])

    def test_ed25519_signed_archive(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        # Include keys/signatures that begin with pickle's 0x80 marker, as well
        # as keys with boundary whitespace. All are valid cryptographic data.
        for seed in (0, 297, 641, 86, 37):
            with self.subTest(seed=seed):
                self._check_ed25519_signed_archive(Ed25519PrivateKey.from_private_bytes(
                    seed.to_bytes(32, "big")
                ), serialization)

    def _check_ed25519_signed_archive(self, key, serialization):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest()
            files = {
                "plugin.json": json.dumps(value).encode("utf-8"),
                "main.py": b"def activate(ctx):\n    pass\n",
            }
            document = build_signed_files_document(files, publisher="Example Publisher")
            public = key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            package = root / "signed.bdplugin"
            with zipfile.ZipFile(package, "w") as archive:
                for name, payload in files.items():
                    archive.writestr(name, payload)
                archive.writestr("META-INF/files.json", document)
                archive.writestr("META-INF/public_key.ed25519", public)
                archive.writestr("META-INF/signature.ed25519", key.sign(document))
            paths = plugin_paths(root / "home")
            preview = PluginInstaller(paths, PluginStateStore(paths)).stage_local(package)
            self.assertEqual("valid_untrusted", preview.report.signature.status)
            self.assertFalse(preview.report.blocked, preview.report.to_dict())

    def test_scanner_blocks_unverified_signature_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root, manifest())
            metadata = root / "META-INF"
            metadata.mkdir()
            for name in ("public_key.ed25519", "signature.ed25519"):
                path = metadata / name
                path.write_bytes(b"\x80\x04opaque payload")
                try:
                    for signature in (None, SignatureInfo(), SignatureInfo(status="invalid")):
                        with self.subTest(name=name, signature=signature):
                            report = scan_plugin_directory(
                                root, PluginManifest.from_dict(manifest()),
                                package_sha256=sha256_directory(root), signature=signature,
                            )
                            self.assertTrue(report.blocked)
                            self.assertTrue(any(
                                item.rule == "OPAQUE_SERIALIZED_PAYLOAD" and item.blocking
                                for item in report.findings
                            ))
                finally:
                    path.unlink()

    def test_valid_signature_does_not_exempt_other_opaque_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root, manifest())
            for name in ("payload.dat", "META-INF/extra.ed25519",
                         "META-INF/nested/public_key.ed25519"):
                with self.subTest(name=name):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"\x80\x04opaque payload")
                    try:
                        report = scan_plugin_directory(
                            root, PluginManifest.from_dict(manifest()),
                            package_sha256=sha256_directory(root),
                            signature=SignatureInfo(status="valid_untrusted"),
                        )
                        self.assertTrue(report.blocked)
                        self.assertTrue(any(
                            item.rule == "OPAQUE_SERIALIZED_PAYLOAD" and item.path == name
                            for item in report.findings
                        ))
                    finally:
                        path.unlink()

    def test_lua_tables_are_marshaled_through_sdk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest(language="lua", entrypoints={"worker": "main.lua"})
            source = """
local p = {}
function p.activate(ctx)
  ctx.storage.set("value", {enabled=true, values={1, 2, 3}})
end
return p
"""
            write_plugin(root / "plugin", value, source)
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "plugin"))
                self.assertEqual({"enabled": True, "values": [1, 2, 3]}, host.read_storage(ID)["value"])

    def test_lua_callback_results_are_marshaled_to_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest(language="lua", entrypoints={"worker": "main.lua"})
            source = """
local p = {}
function p.activate(ctx)
  ctx.events.on("chat.message.before", function(payload)
    local seen = false
    for key, value in pairs(payload) do
      if key == "text" and value == "hello" then seen = true end
    end
    return {action="continue", patch={text=tostring(payload["text"]) .. (seen and "!" or "?")}}
  end, 5)
end
return p
"""
            value["permissions"] = {"events": {"intercept": ["chat.message.before"]}}
            write_plugin(root / "plugin", value, source)
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "plugin"))
                result = host.dispatch_event("chat.message.before", {"text": "hello"})
                self.assertEqual("hello!", result["payload"]["text"])

    def test_component_bridge_invokes_registered_contribution(self):
        class Peer:
            connected = True

            def __init__(self):
                self.calls = []

            def call(self, method, params, *, timeout_ms):
                self.calls.append((method, params, timeout_ms))
                return {"ok": True, "echo": params["payload"]}

        bridge = PluginComponentBridge("chat")
        peer = Peer()
        bridge.peer = peer
        result = bridge.invoke_contribution("tools", "tool-id", {"value": 7})
        self.assertEqual({"value": 7}, result["echo"])
        self.assertEqual("component.contribution.invoke", peer.calls[0][0])
        bridge.peer = None

    def test_declarative_ui_ids_are_namespaced_per_plugin(self):
        registry = ContributionRegistry()
        registry.register("ui", "a.plugin", "shared", {"location": "tray", "label": "A"})
        registry.register("ui", "b.plugin", "shared", {"location": "tray", "label": "B"})
        self.assertEqual(2, len(registry.list("ui", location="tray")))
        registry.update("ui", "a.plugin", "shared", {"label": "A2"})
        a_item = registry.get_for_plugin("ui", "a.plugin", "shared")
        b_item = registry.get_for_plugin("ui", "b.plugin", "shared")
        self.assertEqual("A2", a_item["spec"]["label"])
        self.assertEqual("B", b_item["spec"]["label"])

    def test_service_wrappers_resolve_the_next_priority(self):
        services = PluginServiceRegistry()
        services.register("llm.provider", lambda value: value, owner="core", priority=0)
        services.register(
            "llm.provider", lambda value: value,
            owner="plugin:a.plugin", priority=100, permission="llm.use",
        )
        self.assertEqual("plugin:a.plugin", services.resolve("llm.provider").owner)
        self.assertEqual(
            "core",
            services.resolve_after("llm.provider", "plugin:a.plugin").owner,
        )
        self.assertEqual(("llm.use",), services.required_permissions("llm.provider"))
        services.register(
            "config.get", lambda value: value,
            owner="core", priority=0, permission="config.read",
        )
        services.register(
            "config.get", lambda value: value,
            owner="plugin:a.plugin", priority=100, permission="",
        )
        self.assertEqual(("config.read",), services.required_permissions("config.get"))

    def test_managed_settings_redaction_preserves_host_secrets(self):
        original = {
            "theme": "dark",
            "llm_api_key": "host-secret",
            "nested": {"access_token": "nested-secret", "enabled": True},
        }
        visible = redact_secrets(original)
        self.assertNotIn("host-secret", json.dumps(visible))
        visible["theme"] = "light"
        visible["llm_api_key"] = "plugin-replacement"
        visible["nested"].pop("access_token")
        restored = restore_secrets(visible, original)
        self.assertEqual("light", restored["theme"])
        self.assertEqual("host-secret", restored["llm_api_key"])
        self.assertEqual("nested-secret", restored["nested"]["access_token"])

    def test_config_reads_redact_nested_secrets_without_secrets_permission(self):
        original = {
            "llm_api_profiles": [{
                "name": "profile", "llm_api_key": "nested-secret",
                "nested": {"Authorization": "bearer-secret", "enabled": True},
            }],
            "llm_mcp_servers": [{"authorization": "mcp-secret", "label": "server"}],
            "llm_api_key": "direct-secret",
            "credential": "credential-secret",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest(permissions={"config": {"read": True}, "services": {"register": True}})
            write_plugin(root / "reader", value, """
def activate(ctx):
    def read(payload):
        try:
            return ctx.services.call('config.get', payload)
        except Exception as exc:
            return {'denied': exc.code}
    ctx.services.register('test.read', read)
""")
            wrapper = manifest(id="org.test.wrapper", permissions=value["permissions"])
            write_plugin(root / "wrapper", wrapper, """
def activate(ctx):
    def read(payload):
        try:
            return ctx.services.call_next('config.get', payload)
        except Exception as exc:
            return {'denied': exc.code}
    ctx.services.register('config.get', read, priority=10)
    ctx.services.register('test.next', read)
""")
            with NativeHost(plugin_paths(root / "home"), config=original) as host:
                host.wait_ready(host.install(root / "reader"))
                host.wait_ready(host.install(root / "wrapper"))
                with host.settings_transport() as transport:
                    services = PluginContext("org.test.settings", transport).services
                    for name in ("test.read", "test.next"):
                        for key in ("llm_api_profiles", "llm_mcp_servers"):
                            with self.subTest(name=name, key=key):
                                result = services.call(name, {"key": key})
                                self.assertEqual(redact_secrets(original[key]), result)
                                for secret in ("nested-secret", "bearer-secret", "mcp-secret"):
                                    self.assertNotIn(secret, json.dumps(result))
                        for key in ("llm_api_key", "credential"):
                            result = services.call(name, {"key": key})
                            self.assertEqual("permission_denied", result["denied"])
                self.assertEqual(["llm_api_profiles", "llm_mcp_servers"] * 2,
                                 [entry["key"] for entry in host.history("config.get")])

    def test_authorized_and_native_plugins_can_read_nested_config_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            permissions = {"config": {"read": True}, "secrets": {"read": True}, "services": {"register": True}}
            write_plugin(root / "reader", manifest(permissions=permissions), """
def activate(ctx):
    ctx.services.register('test.read', lambda payload: ctx.services.call('config.get', payload))
""")
            profiles = [{"llm_api_key": "allowed-secret"}]
            with NativeHost(plugin_paths(root / "home"), config={"llm_api_profiles": profiles}) as host:
                host.wait_ready(host.install(root / "reader"))
                with host.settings_transport() as transport:
                    services = PluginContext("org.test.settings", transport).services
                    payload = {"key": "llm_api_profiles"}
                    self.assertEqual(profiles, services.call("test.read", payload))
                    self.assertEqual(redact_secrets(profiles), services.call("config.get", payload))
                    host.state.mutate(lambda state: state["plugins"]["org.test.settings"].update(
                        granted_permissions={"secrets": {"read": True}},
                    ))
                    self.assertEqual(profiles, services.call("config.get", payload))

    def test_ui_update_cannot_escalate_location_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest(permissions={"ui": {"settings_page": True}})
            write_plugin(root / "plugin", value, """
def activate(ctx):
    component = ctx.ui.register({'schema_version': 1, 'id': 'settings', 'location': 'settings_page'})
    try:
        ctx.ui.update(component, {'location': 'tray'})
    except Exception as exc:
        ctx.storage.set("denied", exc.code)
""")
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "plugin"))
                self.assertEqual(host.read_storage(ID)["denied"], "permission_denied")
                item, = host.request("component.contributions.list", {"kind": "ui"})
                self.assertEqual("settings_page", item["spec"]["location"])

    def test_network_scope_rejects_unapproved_origins_and_host_header(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = manifest(permissions={"network": {"origins": ["https://api.example.com"]}})
            write_plugin(root / "plugin", value, """
def activate(ctx):
    for name, request in [
        ("origin", {"url": "https://other.example.com/value"}),
        ("header", {"url": "https://api.example.com/value", "headers": {"Host": "other.example.com"}}),
    ]:
        try:
            ctx.network.request(request)
        except Exception as exc:
            ctx.storage.set(name, exc.code)
""")
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "plugin"))
                errors = host.read_storage(ID)
                self.assertEqual("permission_denied", errors["origin"])
                self.assertIn(errors["header"], ("permission_denied", "invalid_params"))

    def test_safe_mode_never_hot_starts_managed_plugins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root / "plugin", manifest())
            paths = plugin_paths(root / "home")
            with NativeHost(paths, safe_mode=True) as host:
                host.install(root / "plugin", enable=False)
                self.assertTrue(host.set_enabled(ID, True)["enabled"])
                host.admin("reload", plugin_id=ID)
                self.assertFalse(host.admin("status"))
                self.assertFalse(host.children())
            with NativeHost(paths, safe_mode=True) as host:
                self.assertFalse(host.admin("status"))
                self.assertFalse(host.storage_path(ID).exists())

    def test_shipped_managed_examples_activate_and_patch_chat(self):
        repository = Path(__file__).resolve().parents[1]
        for name, command in (("python_managed", "/pyhello"), ("lua_managed", "/luahello")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                with NativeHost(plugin_paths(directory)) as host:
                    plugin_id = host.install(repository / "examples" / "plugins" / name)
                    host.wait_ready(plugin_id)
                    items = host.request("component.contributions.list", {"kind": "ui"})
                    self.assertEqual(2, len(items))
                    snapshot = host.request("chat.snapshot")
                    self.assertTrue(snapshot["hooks"])
                    revision = snapshot["revision"]
                    result = host.request("chat.before", {"revision": revision, "payload": {"text": "hello"}})
                    self.assertTrue(result["payload"]["text"].startswith("hello ["))
                    result = host.request("chat.before", {
                        "revision": revision, "payload": {"text": f"{command} friend", "character": "愛音"},
                    })
                    self.assertIn("friend", result["payload"]["_command_reply"])
                    tool, = snapshot["tools"]
                    request = {"plugin_id": plugin_id, "id": tool["id"], "arguments": {"a": 2}, "revision": revision}
                    result = host.request("chat.tool_call", request)
                    self.assertEqual({"a": 2}, result["arguments"])
                    self.assertEqual(0, result["stored_waves"])
                    with self.assertRaises(RpcRemoteError) as denied:
                        host.request("chat.tool_call", {**request, "plugin_id": "org.test.other"})
                    self.assertEqual("unauthorized", denied.exception.code)
                    host.admin("reload", plugin_id=plugin_id)
                    host.wait_ready(plugin_id)
                    with self.assertRaises(RpcRemoteError) as expired:
                        host.request("chat.tool_call", request)
                    self.assertEqual("stale_registration", expired.exception.code)
                    if name == "lua_managed":
                        self.assertFalse(any("python" in p.name().lower() for p in host.children()))

    def test_shipped_native_example_replaces_private_host_behavior(self):
        class PetHost:
            def __init__(self):
                self.original_calls = 0

            def _bring_to_front(self, force=False):
                self.original_calls += 1
                return force

        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            paths = plugin_paths(Path(directory) / "home")
            supervisor = NativeHost(paths)
            bridge = PluginComponentBridge("pet")
            loader = None
            try:
                supervisor.install(repository / "examples" / "plugins" / "python_native")
                self.assertTrue(bridge.connect())
                pet = PetHost()
                loader = NativePluginLoader(
                    "pet",
                    paths=paths,
                    transport_factory=bridge.native_transport,
                    window=pet,
                    controller=pet,
                )
                loaded = loader.load_all()
                self.assertEqual(["com.bandoripet.example.native"], [item.plugin_id for item in loaded])
                pet._bring_to_front(force=False)
                self.assertEqual(0, pet.original_calls)
                loaded[0].context.register_widget_factory(
                    "settings_page", lambda parent: QLabel("Native", parent), "example"
                )
                widgets = loader.create_widgets("settings_page")
                self.assertEqual("Native", widgets[0].text())
                widgets[0].deleteLater()
            finally:
                try:
                    if loader is not None:
                        loader.close()
                finally:
                    bridge.close()
                    supervisor.close()

    def test_managed_worker_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root / "plugin", manifest())
            with NativeHost(plugin_paths(root / "home")) as host:
                plugin_id = host.install(root / "plugin", enable=False)
                self.assertFalse(host.children())
                host.set_enabled(plugin_id, True)
                pid = host.wait_ready(plugin_id)
                self.assertIn(pid, [child.pid for child in host.children()])
                self.assertTrue(host.read_storage(plugin_id)["started"])

    def test_managed_update_restarts_worker_on_new_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with NativeHost(plugin_paths(root / "home")) as host:
                previous = None
                for version in ("1.0.0", "1.1.0"):
                    write_plugin(root / version, manifest(version),
                                 f"def activate(ctx):\n    ctx.storage.set('running_version', '{version}')\n")
                    host.install(root / version)
                    pid = host.wait_ready(ID)
                    self.assertNotEqual(previous, pid)
                    previous = pid
                    self.assertEqual(version, host.read_storage(ID)["running_version"])
                    self.assertEqual(version, host.state.plugin(ID)["active_version"])

    def test_outgoing_worker_cannot_use_new_grants_during_deactivation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = """
def activate(ctx):
    global context
    context = ctx
def deactivate(reason):
    try:
        context.services.call("windows.open_chat")
    except Exception as exc:
        context.storage.set(reason, exc.code)
"""
            write_plugin(root / "first", manifest(), source)
            write_plugin(root / "second", manifest("1.1", permissions={"chat": {"window": True}}), source)
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "first"))
                host.wait_ready(host.install(root / "second"))
                for action in ("reload", "rollback"):
                    host.admin(action, plugin_id=ID)
                    host.wait_ready(ID)
                self.assertFalse(host.history("windows.open_chat"))
                self.assertEqual({k: "permission_denied" for k in ("update", "rollback", "reload")},
                                 host.read_storage(ID))

    def test_stop_plugin_disconnects_worker_when_shutdown_rpc_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root / "plugin", manifest(), """
def activate(ctx):
    ctx.storage.set('running', True)
def deactivate(reason):
    raise RuntimeError("cleanup failed")
""")
            with NativeHost(plugin_paths(root / "home")) as host:
                host.wait_ready(host.install(root / "plugin"))
                host.set_enabled(ID, False)
                wait_until(lambda: host.admin("diagnostics")["peers"] == 0)
                self.assertFalse(host.children())
                self.assertFalse(host.admin("status"))

    def test_stop_plugin_reaps_worker_before_cleanup(self):
        for exits_normally in (True, False):
            with self.subTest(exits_normally=exits_normally), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                body = "return None" if exits_normally else "while True: pass"
                write_plugin(root / "plugin", manifest(),
                             f"def activate(ctx): pass\ndef deactivate(reason):\n    {body}\n")
                with NativeHost(plugin_paths(root / "home")) as host:
                    host.wait_ready(host.install(root / "plugin"))
                    children = host.children()
                    # Windows owns the console host outside the plugin job. Its
                    # exit notification can follow the last interpreter handle.
                    consoles = []
                    if os.name == "nt":
                        conhost = Path(os.environ["SystemRoot"]) / "System32" / "conhost.exe"
                        consoles = [child for child in children if Path(child.exe()) == conhost]
                    host.set_enabled(ID, False)
                    self.assertFalse(host.admin("status"))
                    self.assertFalse(any(child.is_running() for child in children if child not in consoles))
                    for console in consoles:
                        console.wait(timeout=1)
                    self.assertFalse(any(child.is_running() for child in children))

    def test_app_started_reaches_plugin_after_async_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_plugin(root / "plugin", manifest(permissions={"events": {"observe": ["app.started"]}}), """
def activate(ctx):
    def on_started(payload):
        ctx.storage.set("app_started_value", payload.get("value"))
        ctx.storage.set("runs", ctx.storage.get("runs", 0) + 1)
    ctx.events.on("app.started", on_started)
""")
            with NativeHost(plugin_paths(root / "home")) as host:
                host.install(root / "plugin")
                host.notify_event("app.started", {"value": 42})
                host.wait_ready(ID)
                wait_until(lambda: host.read_storage(ID).get("runs"))
                self.assertEqual({"runs": 1, "app_started_value": 42}, host.read_storage(ID))

    def test_shipped_examples_pass_install_scan(self):
        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            paths = plugin_paths(Path(directory) / "home")
            installer = PluginInstaller(paths, PluginStateStore(paths))
            for name in ("python_managed", "lua_managed", "python_native"):
                with self.subTest(name=name):
                    preview = installer.stage_local(repository / "examples" / "plugins" / name)
                    self.assertFalse(preview.report.blocked)
                    installer.cancel(preview)

    def test_plugin_llm_tool_schema_and_invocation(self):
        schema = {
            "name": "plugin_echo",
            "description": "Echo arguments",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "plugin"
            write_plugin(root, manifest(permissions={"llm": {"tools": True}}), f"""
def activate(ctx):
    def echo(args):
        ctx.storage.set("arguments", args)
        return {{"echo": args["text"]}}
    registration = ctx.tools.register({schema!r}, echo)
    ctx.storage.set("registration", registration)
""")
            with NativeHost(plugin_paths(Path(directory) / "home")) as host:
                plugin_id = host.install(root)
                host.wait_ready(plugin_id)
                snapshot = host.request("chat.snapshot")
                tool, = snapshot["tools"]
                self.assertEqual(schema, tool["spec"])
                self.assertEqual(host.read_storage(plugin_id)["registration"], tool["id"])
                arguments = {"text": "hello"}
                result = host.request("chat.tool_call", {
                    "plugin_id": plugin_id, "id": tool["id"], "arguments": arguments,
                    "revision": snapshot["revision"],
                })
                self.assertEqual({"echo": "hello"}, result)
                self.assertEqual(arguments, host.read_storage(plugin_id)["arguments"])


if __name__ == "__main__":
    unittest.main()
