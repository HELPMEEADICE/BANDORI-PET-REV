import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qs, urlparse

import pytest

import bandori_companion.companion_security as companion_security
from bandori_companion.companion_security import CompanionSecurityStore


class FakeConfig:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def save(self):
        return True

    def load(self):
        return True


def _decode_pairing(uri):
    encoded = parse_qs(urlparse(uri).query)["data"][0]
    encoded += "=" * ((4 - len(encoded) % 4) % 4)
    return json.loads(base64.urlsafe_b64decode(encoded))


def test_concurrent_identity_creation_observes_one_complete_key_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path))
    config = FakeConfig()
    config.set("companion_instance_id", "72436e8e-f822-412b-990b-a3c7f5f3a273")
    gate = Barrier(8, timeout=10)

    def initialize():
        gate.wait()
        return CompanionSecurityStore(config).ensure_tls_identity()

    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = [pool.submit(initialize) for _ in range(8)]
        identities = [task.result(timeout=15) for task in tasks]
    cert, key, pin = identities[0]
    assert all(item == identities[0] for item in identities)
    assert pin
    assert set(cert.parent.iterdir()) == {cert, key}


def test_missing_certificate_reuses_existing_key_and_mismatched_pair_never_issues_token(tmp_path, monkeypatch):
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path))
    config = FakeConfig()
    store = CompanionSecurityStore(config)
    cert, key, pin = store.ensure_tls_identity()
    original_key = key.read_bytes()
    cert.unlink()
    assert store.ensure_tls_identity()[2] == pin
    assert key.read_bytes() == original_key
    previous = cert.read_bytes()
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path / "other"))
    _, other, _ = store.ensure_tls_identity()
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path))
    key.write_bytes(other.read_bytes())
    with pytest.raises(ValueError, match="Mismatched"):
        store.issue_pairing(profile_key="alpha", host_candidates=["127.0.0.1"], port=38474)
    assert not config.get("companion_pairing_token_hash")
    assert key.read_bytes() == other.read_bytes()
    assert cert.read_bytes() == previous
    key.unlink()
    with pytest.raises(ValueError, match="Missing"):
        store.ensure_tls_identity()
    assert not key.exists()
    assert cert.read_bytes() == previous


def test_pairing_is_one_time_hashed_and_revocable(tmp_path, monkeypatch):
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path))
    config = FakeConfig()
    security = CompanionSecurityStore(config)
    pairing = security.issue_pairing(profile_key="alice", host_candidates=["192.168.1.7"], port=38474)
    payload = _decode_pairing(pairing["uri"])

    assert payload["v"] == 1
    assert payload["hosts"] == ["192.168.1.7"]
    assert payload["pinSha256"] == security.ensure_tls_identity()[2]

    assert config.get("companion_pairing_token_hash") == hashlib.sha256(payload["token"].encode()).hexdigest()
    assert payload["token"] not in json.dumps(config.values)
    assert config.get("companion_pairing_profile_key") == "alice"
    assert config.get("companion_pairing_expires_at") == payload["expiresAt"]
    assert payload["expiresAt"] > companion_security._utc_millis()

    # The native listener atomically consumes the bootstrap and writes the
    # authenticated record. Qt may revoke that device without touching peers.
    other = {"id": "c18d0870-f960-4e2f-9722-02d64415e024", "profile_key": "bob"}
    device_id = "1efdbd91-1868-4fbd-8385-8f01cd82bceb"
    paired = {"id": device_id, "name": "Pixel", "profile_key": "alice",
              "credential_hash": hashlib.sha256(b"synthetic device credential").hexdigest()}
    config.set("companion_paired_devices", [paired, other])
    assert security.revoke(device_id)
    assert config.get("companion_paired_devices") == [other]
    assert not security.revoke(device_id)


def test_pairing_expiration_and_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(companion_security, "app_data_dir", lambda: str(tmp_path))
    config = FakeConfig()
    security = CompanionSecurityStore(config)
    monkeypatch.setattr(companion_security, "_utc_millis", lambda: 10_000)
    first = security.issue_pairing(profile_key="default", host_candidates=["127.0.0.1"], port=38474)
    assert first["payload"]["expiresAt"] == 10_000 + companion_security.PAIRING_TTL_SECONDS * 1000
    monkeypatch.setattr(companion_security, "_utc_millis", lambda: first["payload"]["expiresAt"] + 1)
    second = security.issue_pairing(profile_key="next", host_candidates=["127.0.0.1"], port=38474)
    assert second["payload"]["expiresAt"] > first["payload"]["expiresAt"]
    assert first["payload"]["token"] != second["payload"]["token"]
    digest = config.get("companion_pairing_token_hash")
    assert digest == hashlib.sha256(second["payload"]["token"].encode()).hexdigest()
    assert config.get("companion_pairing_profile_key") == "next"
