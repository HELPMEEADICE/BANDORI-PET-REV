"""Run the private settings client under the real host, without advertising on a LAN."""
import inspect
import json
import os
from pathlib import Path
import socket
import sys

import pytest

from tests.native_runtime import ROOT, running

DEVICE = "e3ab855a-6ce4-4457-8ef1-052db1f88b57"
OTHER = "dc2a887c-0758-4f15-813f-d3cbb7121951"


def _owned_settings(profile, device, other):
    """Copied into a fresh installation. Never log the one-time URI or addresses."""
    import base64
    import hashlib
    import json
    import os
    from pathlib import Path
    import time

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    from bandori_core.runtime_client import RuntimeClient, RuntimeErrorResponse

    assert os.environ.get("BANDORI_RUNTIME_API") == "1"
    root = Path(os.environ["BANDORI_PET_DATA_DIR"])

    def saved():
        return json.loads((root / "config.json").read_text(encoding="utf-8"))

    port = saved()["companion_port"]
    with os.fdopen(os.dup(1), "wb") as output:
        client = RuntimeClient(output, lambda _: None)
        client.start()

        def call(method, params, timeout=10):
            return client.request(method, params, timeout=timeout)[1].result(timeout=12)

        def reject(code, method, params, timeout=10):
            try:
                call(method, params, timeout)
            except RuntimeErrorResponse as exc:
                assert str(exc) == code
            else:
                raise AssertionError("sensitive operation was accepted")

        issue = "companion.issue_pairing"
        revoke = "companion.revoke"
        request = {"profile_key": profile, "port": port}
        reject("conflict", issue, request)
        assert not saved().get("companion_pairing_token_hash")
        assert not (root / "companion").exists()
        call("config.patch", {"changes": {"companion_enabled": True}})
        # A real activation may win the initial instance-ID transaction.
        until = time.monotonic() + 6
        while not saved().get("companion_instance_id"):
            assert time.monotonic() < until
            time.sleep(0.01)
        reject("conflict", issue, dict(request, profile_key="different-profile"))
        reject("timeout", issue, request, -5)
        assert not saved().get("companion_pairing_token_hash")
        prev = ""
        for _ in range(2):
            reply = call(issue, request)
            assert set(reply) == {"uri", "expiresAt"}
            data = reply["uri"].removeprefix("bandoripet://pair?data=")
            payload = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
            cert = x509.load_pem_x509_certificate((root / "companion/identity-cert.pem").read_bytes())
            spki = cert.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            assert base64.b64decode(payload["pinSha256"]) == hashlib.sha256(spki).digest()
            assert payload["instanceId"] == saved()["companion_instance_id"]
            assert payload["port"] == port and payload["v"] == 1 and payload["hosts"]
            assert payload["expiresAt"] == reply["expiresAt"] == saved()["companion_pairing_expires_at"]
            assert saved()["companion_pairing_profile_key"] == profile
            token = payload["token"]
            assert token and token != prev and token not in json.dumps(saved())
            assert hashlib.sha256(token.encode()).hexdigest() == saved()["companion_pairing_token_hash"]
            prev = token
        reject("timeout", revoke, {"device_id": device}, -5)
        assert len(saved()["companion_paired_devices"]) == 2
        assert call(revoke, {"device_id": device}) is True
        assert call(revoke, {"device_id": device}) is False
        assert [row["id"] for row in saved()["companion_paired_devices"]] == [other]
        call("config.patch", {"changes": {"companion_enabled": False}})
        before = saved()["companion_pairing_token_hash"]
        reject("conflict", issue, request)
        assert saved()["companion_pairing_token_hash"] == before
        client.close()
    (root / "fixture" / "pairing-complete").touch()


@pytest.mark.parametrize(("active", "legacy", "profile"), [
    ("alpha", "", "alpha"),
    ("", "", "__default__"),
    ("", "旧用户名", "旧用户名"),
])
def test_managed_pairing_is_private_rotates_and_revokes_without_writing_on_expiry(
        tmp_path, monkeypatch, active, legacy, profile):
    # An exclusive loopback bind prevents the real WSS listener from binding
    # its wildcard address. The settings action and TLS identity are real.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    with socket.socket() as guard:
        if os.name == "nt":
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        guard.bind(("127.0.0.1", 0))
        guard.listen(1)
        port = guard.getsockname()[1]
        config = dict(companion_enabled=False, companion_port=port, companion_device_name="测试桌面",
                      companion_paired_devices=[{"id": k, "credential_hash": "test-private"} for k in (DEVICE, OTHER)],
                      active_user_profile=active, user_name=legacy, user_profiles=[{"key": active}] if active else [])
        with running(tmp_path / "临时桌面 pairing", config=config, dev=True) as host:
            pet = host.pet()
            host.call("runtime.subscribe", topics=["configuration.changed"])
            for method in ("companion.issue_pairing", "companion.revoke"):
                assert host.receive(host.request(method))["error"]["code"] == "forbidden"
            assert host.saved().get("companion_enabled") is False
            script = host.root / "settings_process.py"
            script.write_text(
                f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n" + inspect.getsource(_owned_settings)
                + f"\n_owned_settings({profile!r}, {DEVICE!r}, {OTHER!r})\n", encoding="utf-8",
            )
            host.call("settings.open")
            host.until(lambda state: not any(c["kind"] == "settings" for c in state["children"]), timeout=18)
            assert (host.fixture / "pairing-complete").is_file(), host.errors[-8:]
            disk = host.saved()
            assert disk["companion_enabled"] is False
            host.until(lambda _: any("companion_pairing_token_hash" in line for line in host.logs(pet, "control")))
            control = host.logs(pet, "control")
            for log in [json.dumps(host.events), *host.errors, *control]:
                assert all(value not in log for value in (
                    "bandoripet://pair?", "test-private", disk["companion_pairing_token_hash"],
                ))
            for key in ("companion_pairing_token_hash", "companion_paired_devices"):
                assert host.receive(host.request("config.get", key=key))["error"]["code"] == "invalid_request"
