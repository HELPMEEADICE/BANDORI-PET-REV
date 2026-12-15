"""Exercise atomic writes through the same native bridge used by the app."""

import hashlib
import io
import json

import pytest

from bandori_core import app_update, data_package


@pytest.mark.parametrize("failure", ["oversize", "network", "checksum", None])
def test_download_does_not_publish_incomplete_bytes(tmp_path, monkeypatch, failure):
    pytest.importorskip("bandori_core._pet_update")
    monkeypatch.setattr(app_update.tempfile, "gettempdir", lambda: str(tmp_path))
    target = tmp_path / "BandoriPetUpdate" / "test.zip"
    target.parent.mkdir()
    target.write_bytes(b"previous")
    data = b"this is the new archive"

    class Response(io.BytesIO):
        def read(self, size):
            if self.tell() and failure == "network":
                raise OSError("connection lost")
            return super().read(4)

    monkeypatch.setattr(app_update, "_open_url", lambda *a, **kw: Response(data))

    def run():
        return app_update._download_asset(
            "https://example.invalid/test.zip", target.name,
            1 if failure == "oversize" else len(data),
            "0" * 64 if failure == "checksum" else hashlib.sha256(data).hexdigest(),
        )

    if failure:
        with pytest.raises(OSError if failure == "network" else RuntimeError):
            run()
        assert target.read_bytes() == b"previous"
    else:
        assert run() == target
        assert target.read_bytes() == data
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("native", [True, False])
def test_bundle_export_keeps_previous_on_error(tmp_path, monkeypatch, native):
    if native:
        pytest.importorskip("bandori_core._pet_update")
    else:
        monkeypatch.setattr(data_package, "_pet_update", None)
    path = tmp_path / "设置.json"
    path.write_bytes(b"old")
    with pytest.raises(ValueError):
        data_package.save_data_package(path, {"nested": [float("inf")]})
    assert path.read_bytes() == b"old"
    payload = {"settings": ["愛音"]}
    data_package.save_data_package(path, payload)
    assert json.loads(path.read_text(encoding="utf-8")) == payload
    assert list(tmp_path.iterdir()) == [path]


def test_native_numeric_boundaries():
    native = pytest.importorskip("bandori_core._pet_update")
    for maximum in (2**63 - 1, 2**64 - 1):
        native.validate_numbers({"a": [(maximum, -2**63)]}, "bundle", maximum)
        for invalid in (maximum + 1, -2**63 - 1, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="bundle"):
                native.validate_numbers({"a": [(invalid,)]}, "bundle", maximum)
