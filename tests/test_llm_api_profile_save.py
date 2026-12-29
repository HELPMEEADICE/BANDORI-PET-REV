import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

from settings_window.llm_profiles import displayed_profile, matching_profile, normalized_profiles
from settings_window.pages.llm import LLMPageMixin, LLM_API_PROFILE_KEYS


def _profile(**overrides):
    profile = {
        "name": "DS",
        "llm_api_url": "https://example.test/v1/chat/completions",
        "llm_api_key": "secret",
        "llm_model_id": "model-main",
        "llm_aux_api_url": "",
        "llm_aux_api_key": "",
        "llm_aux_model_id": "model-vision",
        "llm_aux_enable_thinking": None,
        "llm_aux_vision_fallback_enabled": True,
        "llm_live2d_outfit_recognition_enabled": False,
        "llm_api_mode": "chat_completions",
        "llm_web_search_enabled": True,
        "llm_web_search_engine": "bing_cn",
        "llm_web_search_show_sources": True,
        "llm_web_fetch_enabled": True,
        "llm_auto_continue_enabled": False,
        "llm_auto_continue_max_turns": 5,
        "llm_chat_history_message_limit": 40,
        "llm_compact_history_message_limit": 12,
        "llm_cross_chat_history_enabled": True,
        "llm_enable_thinking": None,
        "llm_show_reasoning": True,
    }
    profile.update(overrides)
    return profile


class _ConfigStub:
    def __init__(self):
        self.data = {
            "llm_api_profiles": [],
            "llm_active_api_profile": "",
        }
        self.saved = False
        self.save_result = True
        self.save_exception = None

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def save(self):
        self.saved = True
        if self.save_exception is not None:
            raise self.save_exception
        return self.save_result


class _TextStub:
    def __init__(self, value):
        self.value = value

    def text(self):
        return self.value

    def clear(self):
        self.value = ""


class _ComboStub:
    def currentIndex(self):
        return -1

    def itemData(self, _index):
        return ""


class _LLMProfileHarness(LLMPageMixin, QWidget):
    def __init__(self, profile):
        super().__init__()
        self._cfg = _ConfigStub()
        self._profile = profile
        self._llm_api_profile_name = _TextStub(profile["name"])
        self._llm_api_profile_combo = _ComboStub()

    def _llm_config_widgets_ready(self):
        return True

    def _llm_api_profile_widgets_ready(self):
        return True

    def _current_llm_api_profile(self, name):
        return {**self._profile, "name": name}

    def _reload_llm_api_profiles(self, selected_name=""):
        self.reloaded_name = selected_name

    def _update_current_llm_api_profile_label(self):
        pass


class _LLMPageHarness(LLMPageMixin, QWidget):
    def __init__(self):
        super().__init__()
        self._cfg = None
        self._theme_widgets = []
        self._avatar_color_btns = []
        self.profile_label_updates = 0

    def _make_theme_widget(self, widget):
        return widget

    def _connect_theme_changed(self, _callback):
        pass

    def _update_current_llm_api_profile_label(self):
        self.profile_label_updates += 1


class LLMApiProfileSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_save_profile_applies_it_and_clears_modified_state(self):
        profile = _profile()
        harness = _LLMProfileHarness(profile)

        with patch("settings_window.pages.llm.InfoBar.success"):
            self.assertIs(harness._save_llm_api_profile(), True)

        self.assertTrue(harness._cfg.saved)
        self.assertEqual("DS", harness._cfg.get("llm_active_api_profile"))
        self.assertEqual("DS", harness.reloaded_name)
        for key in LLM_API_PROFILE_KEYS:
            self.assertEqual(profile[key], harness._cfg.get(key), key)
        self.assertEqual(("DS", False), harness._applied_llm_api_profile_display_name())

        harness.close()

    def test_save_profile_failure_does_not_report_success(self):
        profile = _profile()
        harness = _LLMProfileHarness(profile)
        harness._cfg.save_result = False

        with patch("settings_window.pages.llm.InfoBar.success") as success_bar, \
             patch("settings_window.pages.llm.InfoBar.error") as error_bar:
            self.assertIs(harness._save_llm_api_profile(), False)

        self.assertTrue(harness._cfg.saved)
        self.assertFalse(success_bar.called)
        self.assertTrue(error_bar.called)
        self.assertFalse(hasattr(harness, "reloaded_name"))

        harness.close()

    def test_save_profile_exception_reports_failure(self):
        profile = _profile()
        harness = _LLMProfileHarness(profile)
        harness._cfg.save_exception = OSError("locked")

        with patch("settings_window.pages.llm.InfoBar.success") as success_bar, \
             patch("settings_window.pages.llm.InfoBar.error") as error_bar:
            self.assertIs(harness._save_llm_api_profile(), False)

        self.assertFalse(success_bar.called)
        self.assertTrue(error_bar.called)
        self.assertFalse(hasattr(harness, "reloaded_name"))

        harness.close()

    def test_delete_profile_failure_does_not_report_success(self):
        profile = _profile()
        harness = _LLMProfileHarness(profile)
        harness._cfg.data.update({
            "llm_api_profiles": [profile],
            "llm_active_api_profile": "DS",
        })
        harness._cfg.save_result = False

        with patch("settings_window.pages.llm.InfoBar.success") as success_bar, \
             patch("settings_window.pages.llm.InfoBar.error") as error_bar:
            self.assertIs(harness._delete_llm_api_profile(), False)

        self.assertFalse(success_bar.called)
        self.assertTrue(error_bar.called)
        self.assertFalse(hasattr(harness, "reloaded_name"))
        self.assertEqual("DS", harness._llm_api_profile_name.text())

        harness.close()

    def test_profile_fields_refresh_modified_state_as_they_change(self):
        harness = _LLMPageHarness()
        page = harness._build_llm_page()
        harness._cfg = _ConfigStub()

        harness._llm_model_id.setText("changed-model")
        self.assertEqual(1, harness.profile_label_updates)

        harness._llm_web_fetch_enabled.setChecked(True)
        self.assertEqual(2, harness.profile_label_updates)

        page.close()
        harness.close()

    def test_profile_normalization_skips_invalid_entries_and_preserves_first_name(self):
        original = _profile(name="  DS ", llm_api_mode="unknown", llm_enable_thinking="false")
        result = normalized_profiles([None, "", {}, original, _profile(llm_model_id="duplicate")])
        self.assertEqual([_profile()], result)
        self.assertEqual("  DS ", original["name"])
        self.assertEqual([], normalized_profiles("not a list"))

    def test_profile_selection_and_modified_badge_keep_different_priorities(self):
        profiles = [_profile(name=name) for name in ("first", "active", "selected")]
        modified = _profile(llm_web_fetch_enabled=False)
        self.assertEqual("selected", matching_profile(modified, profiles, "selected", "active"))
        self.assertEqual("active", matching_profile(modified, profiles, "missing", "active"))
        self.assertEqual(("active", True), displayed_profile(modified, profiles, "active"))
        self.assertEqual("", matching_profile({**modified, "llm_aux_api_key": "other"}, profiles, "selected", "active"))
        profiles.append({**modified, "name": "exact"})
        self.assertEqual("exact", matching_profile(modified, profiles, "selected", "active"))
        self.assertEqual(("exact", False), displayed_profile(modified, profiles, "active"))

    def test_load_config_tolerates_infinite_auto_continue_limit(self):
        harness = _LLMPageHarness()
        page = harness._build_llm_page()
        harness._cfg = _ConfigStub()
        harness._cfg.data["llm_auto_continue_max_turns"] = float("inf")
        harness._cfg.data["llm_active_api_profile"] = "test"
        harness._cfg.active_user_profile = lambda: {"key": "test"}
        harness._llm_config_widgets_ready = lambda: True
        harness._reload_user_profile_combo = lambda _key: None
        harness._load_user_profile_fields = lambda _profile: None
        harness._pov_mode = harness._llm_api_mode
        harness._pov_custom_prompt = harness._llm_custom_system_prompt
        harness._pov_role_character = harness._llm_api_mode
        harness._reload_pov_persona_combo = lambda: None
        harness._on_pov_mode_changed = lambda _index: None
        harness._reload_llm_api_profiles = lambda _name: None

        harness._load_llm_config()

        self.assertEqual(5, harness._llm_auto_continue_max_turns.value())
        self.assertEqual(1, harness.profile_label_updates)
        page.close()
        harness.close()

    def test_apply_profile_tolerates_infinite_auto_continue_limit(self):
        harness = _LLMPageHarness()
        page = harness._build_llm_page()

        harness._apply_llm_api_profile(
            _profile(llm_auto_continue_max_turns=float("inf"))
        )

        self.assertEqual(5, harness._llm_auto_continue_max_turns.value())
        page.close()
        harness.close()

    def test_live_widget_values_are_compared_with_active_profile(self):
        profile = _profile(llm_model_id="saved-model")
        harness = _LLMProfileHarness(profile)
        harness._cfg.data.update({
            "llm_api_profiles": [profile],
            "llm_active_api_profile": "DS",
        })

        self.assertEqual(("DS", False), harness._applied_llm_api_profile_display_name())
        harness._profile = {**profile, "llm_model_id": "changed-model"}
        self.assertEqual(("DS", True), harness._applied_llm_api_profile_display_name())
        harness._profile = {
            **profile,
            "llm_api_url": "",
            "llm_api_key": "",
            "llm_model_id": "",
        }
        self.assertEqual(("DS", True), harness._applied_llm_api_profile_display_name())

        harness.close()


if __name__ == "__main__":
    unittest.main()
