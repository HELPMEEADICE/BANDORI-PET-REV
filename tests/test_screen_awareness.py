import json
import tempfile
import unittest
from pathlib import Path

from bandori_core.config_manager import ConfigManager
from bandori_core.reminder_core import normalize_proactive_companion
from bandori_platform.screen_awareness_config import (
    SCREEN_AWARENESS_MODEL_MODE_AUX,
    SCREEN_AWARENESS_MODEL_MODE_MAIN,
    clamp_screen_awareness_interval,
    clamp_screen_awareness_screenshot_width,
    normalize_screen_patch,
)


class ScreenAwarenessTest(unittest.TestCase):
    def test_numeric_settings_tolerate_infinite_values(self):
        self.assertEqual(30, clamp_screen_awareness_interval(float("inf")))
        self.assertEqual(1920, clamp_screen_awareness_screenshot_width(float("inf")))

    def test_model_mode_normalization_defaults_to_main(self):
        for raw, expected in ((None, SCREEN_AWARENESS_MODEL_MODE_MAIN),
                              ("unknown", SCREEN_AWARENESS_MODEL_MODE_MAIN),
                              ("aux", SCREEN_AWARENESS_MODEL_MODE_AUX)):
            patch = {"screen_awareness_model_mode": raw}
            normalize_screen_patch(patch)
            self.assertEqual(expected, patch["screen_awareness_model_mode"])

    def test_legacy_vision_fields_are_not_kept_in_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "screen_awareness_model_mode": "aux",
                "screen_awareness_vision_api_url": "http://legacy",
                "screen_awareness_vision_api_key": "legacy-key",
                "screen_awareness_vision_model_id": "legacy-model",
                "screen_awareness_vision_enable_thinking": True,
            }), encoding="utf-8")
            config = ConfigManager(path)

        self.assertEqual("aux", config.get("screen_awareness_model_mode"))
        for key in (
            "screen_awareness_vision_api_url",
            "screen_awareness_vision_api_key",
            "screen_awareness_vision_model_id",
            "screen_awareness_vision_enable_thinking",
        ):
            self.assertNotIn(key, config._data)

    def test_legacy_config_inherits_reminder_display_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "reminder_display_mode": "system",
            }), encoding="utf-8")
            config = ConfigManager(path)

        self.assertEqual("system", config.get("screen_awareness_display_mode"))

    def test_legacy_display_mode_migration_is_persisted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "reminder_display_mode": "system",
            }), encoding="utf-8")
            config = ConfigManager(path)
            config.save()
            config.flush_save()
            reloaded = ConfigManager(path)

        self.assertEqual("system", reloaded.get("screen_awareness_display_mode"))

    def test_care_policy_interval_is_the_shared_canonical_value(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "screen_awareness_interval_minutes": 30,
                "proactive_care_policy": {"global_cooldown_minutes": 18},
            }), encoding="utf-8")
            config = ConfigManager(path)

        self.assertEqual(18, config.get("screen_awareness_interval_minutes"))
        self.assertEqual(18, config.get("proactive_care_policy")["global_cooldown_minutes"])

    def test_legacy_screen_interval_migrates_to_shared_interval(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "screen_awareness_interval_minutes": 45,
            }), encoding="utf-8")
            config = ConfigManager(path)

        self.assertEqual(45, config.get("screen_awareness_interval_minutes"))
        self.assertEqual(45, config.get("proactive_care_policy")["global_cooldown_minutes"])

    def test_explicit_screenshot_choice_survives_legacy_activity_setting(self):
        for choice, expected in ((None, False), (False, False), (True, True)):
            with self.subTest(choice=choice), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                data = {"desktop_state_awareness_enabled": True}
                if choice is not None:
                    data["screen_awareness_enabled"] = choice
                path.write_text(json.dumps(data), encoding="utf-8")
                config = ConfigManager(path)
                self.assertTrue(config.save())
                self.assertIs(ConfigManager(path).get("screen_awareness_enabled"), expected)

    def test_activity_permission_does_not_override_screenshot_opt_out(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(json.dumps({
                "desktop_state_awareness_enabled": True,
                "desktop_state_include_window_title": True,
                "desktop_state_idle_seconds": 90,
                "screen_awareness_enabled": False,
            }), encoding="utf-8")
            config = ConfigManager(path)
            config.save()
            config.flush_save()
            saved = json.loads(path.read_text(encoding="utf-8"))

        self.assertFalse(config.get("screen_awareness_enabled"))
        self.assertNotIn("desktop_state_awareness_enabled", saved)
        self.assertNotIn("desktop_state_include_window_title", saved)
        self.assertNotIn("desktop_state_idle_seconds", saved)

    def test_legacy_desktop_state_proactive_item_is_removed(self):
        normalized = normalize_proactive_companion({
            "enabled": True,
            "items": [{
                "id": "desktop_state",
                "kind": "desktop_state",
                "enabled": True,
                "schedule_type": "interval",
                "interval_minutes": 45,
            }],
        })

        self.assertNotIn("desktop_state", {item["id"] for item in normalized["items"]})


if __name__ == "__main__":
    unittest.main()
