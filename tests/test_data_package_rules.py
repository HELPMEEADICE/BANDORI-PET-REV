"""Shared import rules for the Python fallback and native configuration extension."""

import pytest

from bandori_core import data_package as package


@pytest.fixture(params=["python", "native"])
def backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(package, "_bundle", None)
    elif not hasattr(package._bundle, "package_sections"):
        pytest.skip("native package bindings not installed")


def test_sections_and_versions(backend):
    payload = {"format": package.DATA_PACKAGE_FORMAT, "sections": {"llm": {}, "unknown": {}, "tts": []}}
    assert package.package_sections(payload, "all") == {"llm": {}}
    assert package.package_sections(dict(payload, version=1), "llm") == {"llm": {}}
    assert package.package_sections(payload, "unknown") == {}
    for version in (2, True, "1", None):
        with pytest.raises(ValueError, match="version"):
            package.package_sections(dict(payload, version=version), "all")


def test_profile_filtering_and_numeric_coercion(backend):
    values = {
        "llm_api_profiles": [{"name": " custom ", "llm_api_key": "private", "llm_enable_thinking": None}],
        "llm_api_key": "private",
        "fps": "25",
    }
    assert package.import_fields(values, values.keys()) == {
        "fps": 25,
        "llm_api_profiles": [{"name": "custom", "llm_enable_thinking": None}],
    }
    with pytest.raises(ValueError, match="fps"):
        package.import_fields({"fps": True}, ["fps"])
