"""Compare the settings and C ABI paths with the previous Python resolver."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bandori_core.config_manager import ConfigManager
from bandori_live2d import click_motion_presets as presets
from bandori_live2d.live2d_click_actions import CLICK_MOTION_REGIONS, normalize_click_motion_actions

BASELINE = json.loads((Path(__file__).parent / "baselines/click_presets.json").read_text(encoding="utf-8"))


MOTIONS = [
    "SMILE0", "kasumi_smile1", "outfit-Smile_2", "outfit-smile_extra",
    "nf_left", "nf_right2", "nnf_left", "nnf_right", "école_kime３",
    "shame", "pui", "angry", "sad", "serious", "surprised", "other",
]
EXPRESSIONS = [
    "neutral", "idle", "cry", "KASUMI_Smile2", "smile1", "pui", "angry",
    "shame", "expression-serious３", "surprised", "some_default_value", "kime",
]


def test_native_catalog_matches_old_public_python_list():
    assert presets.BUILTIN_CLICK_MOTION_PROFILES == BASELINE["profiles"]
    assert presets.BUILTIN_PROFILE_NAMES == {p["name"] for p in presets.builtin_click_motion_profiles()}


@pytest.mark.parametrize("preset", BASELINE["profiles"], ids=lambda p: p["name"])
def test_all_preset_regions_have_the_same_candidates_and_expression(preset):
    name = preset["name"]
    expected = BASELINE["actions"][name]
    for motion in MOTIONS:
        actual = presets.resolve_preset_to_actions(name, [motion], EXPRESSIONS, "Kasumi")
        for region in CLICK_MOTION_REGIONS:
            allowed = expected["motions"][region]
            assert actual[region]["motion"] == ("__random__" if name == "random" else motion if motion in allowed else "")
            assert actual[region]["expression"] == expected["expressions"][region]

    actual = presets.resolve_preset_to_actions(name, MOTIONS, EXPRESSIONS, "Kasumi")
    assert tuple(actual) == CLICK_MOTION_REGIONS
    for region, action in actual.items():
        assert action["expression"] == expected["expressions"][region]
        assert action["motion"] in (expected["motions"][region] or [""])

    cases = ([], ["plain"], ["plain", "idle0"], ["idle0", "some_default"])
    for expressions, defaults in zip(cases, expected["defaults"], strict=True):
        actions = presets.resolve_preset_to_actions(name, [], expressions)
        assert [a["expression"] for a in actions.values()] == defaults


@pytest.mark.parametrize("tag, names", [
    ("thinking", ["other", "A-NNF-1", "eeto", "odoodo", "plain"]),
    ("idle", ["plain", "default1", "AnotherIdle", "idle2"]),
    ("", ["first", "second"]),
    ("éclat", ["xéclat", "X-ÉCLAT-２", "other"]),
    ("smile", ["kasumi_Smile4", "neutral", "x-smile３", "x-smileX"]),
    ("unknown", ["first", "x_idle", "x_smile", "x_default"]),
])
def test_standalone_helpers_and_handwritten_tag_maps(tag, names):
    expression, motions = BASELINE["tags"][tag]
    assert presets.resolve_expression_by_tag(tag, names, "Kasumi") == expression
    for name in names:
        motion = name if name in motions else ""
        assert presets.resolve_motion_by_tag(tag, [name], "Kasumi") == motion
        for preset in ({"tags": {"head": tag}}, {"name": "auto", "tags": {"head": tag}}):
            actual = presets.resolve_preset_to_actions(preset, [name], names, "Kasumi")
            assert actual["head"] == {"motion": motion if tag else "", "expression": expression if tag else ""}
            for region in CLICK_MOTION_REGIONS[1:]:
                assert actual[region] == {"motion": "", "expression": ""}


def test_custom_profile_load_edit_and_reload_without_native_library(tmp_path):
    config_path = tmp_path / "config.json"
    action = {"head": {"motion": "自定义", "expression": "笑顔"}}
    profile = {"name": "my profile", "click_motion_actions": action}
    config_path.write_text(json.dumps({
        "click_motion_active_profile": "my profile",
        "click_motion_profiles": [profile, {"name": "genki", "click_motion_actions": action}],
    }), encoding="utf-8")
    with patch.object(presets.native_assets, "_load_library", side_effect=AssertionError):
        config = ConfigManager(config_path)
        assert config.get_click_motion_profiles() == [profile]
        assert config.get("click_motion_active_profile") == "my profile"
        action["upper_body_left"] = {"motion": "__none__", "expression": ""}
        config.save_click_motion_profile("my profile", action)
        config.save_click_motion_profile("genki", action)
        config.set_model_action_profile("kasumi", "live", {
            "click_motion_profile_name": "my profile", "click_motion_actions": action,
        })
        assert config.save()
        restored = ConfigManager(config_path)
        assert restored.get_click_motion_profiles() == [profile]
        assert restored.get("click_motion_active_profile") == "my profile"
        assert restored.get_model_action_profile("kasumi", "live") == {
            "click_motion_profile_name": "my profile", "click_motion_actions": action,
        }


def test_settings_and_metadata_worker_use_the_same_native_resolver():
    from settings_window.pages.behavior import BehaviorPageMixin
    from settings_window.workers import ModelDetailMetadataWorker

    item = {"character": "kasumi", "costume": "live"}
    motions, expressions = ["smile1"], ["smile2", "default"]
    manager = SimpleNamespace(get_motion_names=lambda *_: motions, get_expression_names=lambda *_: expressions)
    settings = SimpleNamespace(_model_manager=manager)
    worker = ModelDetailMetadataWorker(manager, item)
    expected = normalize_click_motion_actions(
        BASELINE["worker"],
        motions, expressions,
    )
    assert BehaviorPageMixin._click_motion_profile_actions(settings, "genki", item) == expected
    assert worker._profile_actions("genki", motions, expressions) == expected
