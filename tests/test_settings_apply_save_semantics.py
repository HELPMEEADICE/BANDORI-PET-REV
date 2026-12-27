import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

from bandori_core.config_manager import ConfigManager
from settings_window.pages.behavior import BehaviorPageMixin
from settings_window.pages.chat_integration import ChatIntegrationPageMixin
from settings_window.pages.data import DataManagementPageMixin


class _ConfigStub:
    def __init__(self):
        self.data = {}
        self.saved = False
        self.save_result = True
        self.save_exception = None

    def set(self, key, value):
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)

    def save(self):
        self.saved = True
        if self.save_exception is not None:
            raise self.save_exception
        return self.save_result

    def set_click_motion_active_profile(self, name):
        self.data["click_motion_active_profile"] = name


class _SwitchStub:
    def __init__(self, checked=False):
        self._checked = bool(checked)

    def isChecked(self):
        return self._checked


class _ComboStub:
    def __init__(self, value):
        self._value = value

    def itemData(self, _index):
        return self._value

    def currentIndex(self):
        return 0

    def findData(self, value):
        return 0 if value == "en_US" else 1

    def setCurrentIndex(self, index):
        self._value = "en_US" if index == 0 else "zh_CN"

    def blockSignals(self, _blocked):
        pass


class _ValueStub:
    def __init__(self, value):
        self._value = value
        self.enabled = None

    def value(self):
        return self._value

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)


class _BehaviorHarness(BehaviorPageMixin, QWidget):
    def __init__(self):
        super().__init__()
        self._cfg = _ConfigStub()
        self._live2d_idle_actions_enabled = True
        self._live2d_random_actions_enabled = False
        self._live2d_head_tracking_enabled = True
        self._live2d_mutual_gaze_enabled = False
        self._emotion_behavior_enabled = True
        self._move_all_roles_together = True
        self._birthday_tray_notifications_enabled = False
        self.emitted_settings = []

        class _Signal:
            def __init__(self, owner):
                self._owner = owner

            def emit(self, data):
                self._owner.emitted_settings.append(dict(data))

        self.settings_changed = _Signal(self)


class _DataHarness(DataManagementPageMixin, QWidget):
    def __init__(self):
        super().__init__()
        self._cfg = _ConfigStub()
        self._attachment_cleanup_mode = _ComboStub("auto")
        self._attachment_retention_days = _ValueStub(30)
        self.emitted_settings = []

        class _Signal:
            def __init__(self, owner):
                self._owner = owner

            def emit(self, data):
                self._owner.emitted_settings.append(dict(data))

        self.settings_changed = _Signal(self)


class _ApplyHarness(QWidget):
    from settings_window.settings_window import SettingsWindow

    _on_apply = SettingsWindow._on_apply
    _finish_apply = SettingsWindow._finish_apply
    _current_fps_setting = SettingsWindow._current_fps_setting
    _current_show_fps_setting = SettingsWindow._current_show_fps_setting
    _current_opacity_setting = SettingsWindow._current_opacity_setting
    _current_theme_setting = SettingsWindow._current_theme_setting
    _current_vsync_setting = SettingsWindow._current_vsync_setting
    _current_gpu_acceleration_setting = SettingsWindow._current_gpu_acceleration_setting
    _current_music_bounce_setting = SettingsWindow._current_music_bounce_setting
    _config_save_deferred = SettingsWindow._config_save_deferred

    def __init__(self):
        super().__init__()
        self._launched = False
        self._show_launch = False
        self._current_char = "kasumi"
        self._selected_costume = "default"
        self._cfg = _ConfigStub()
        self._auto_start_supported = False
        self._compact_window_reset_position_pending = False
        self._pet_positions_reset_pending = False
        self.closed = False
        self.settings_payloads = []
        self.model_payloads = []
        self.launches = 0
        self.fail_llm = False
        self._fps = 120
        self._opacity = 1.0
        self._vsync = True
        self._gpu_acceleration = True
        self._game_topmost = False
        self._obs_window_capture_compatible = False
        self._chat_window_normal_window = False
        self._hide_live2d_model = False
        self._live2d_idle_actions_enabled = True
        self._live2d_random_actions_enabled = True
        self._live2d_head_tracking_enabled = True
        self._live2d_mutual_gaze_enabled = False
        self._emotion_behavior_enabled = True
        self._poke_motion = ""
        self._poke_expression = ""
        self._move_all_roles_together = False
        self._birthday_tray_notifications_enabled = True
        self._live2d_quality = "balanced"
        self._live2d_scale = 0
        self._moc_legacy_framing_enabled = False
        self._moc3_leg_crop_enabled = False
        self._moc3_visible_height = 500
        self._configured_models = []
        self._game_topmost_switch = _SwitchStub(False)
        self._obs_window_capture_compatible_switch = _SwitchStub(False)
        self._chat_window_normal_window_switch = _SwitchStub(False)
        self._hide_live2d_model_switch = _SwitchStub(False)
        self._auto_start_switch = _SwitchStub(False)

        class _Signal:
            def __init__(self, sink):
                self._sink = sink

            def emit(self, *args):
                self._sink(*args)

        self.settings_changed = _Signal(lambda data: self.settings_payloads.append(dict(data)))
        self.model_selected = _Signal(lambda char, costume: self.model_payloads.append((char, costume)))
        self.launch_requested = _Signal(lambda: setattr(self, "launches", self.launches + 1))

    def _selected_model_item(self):
        return None

    def _apply_auto_start_setting(self):
        return True

    def _save_llm_config(self, show_info=True):
        return not self.fail_llm

    def _save_tts_config(self, show_info=True):
        return True

    def _save_asr_config(self, show_info=True):
        return True

    def _save_compact_window_config(self, show_info=True, emit_update=False):
        return True

    def _save_chat_integration_config(self, show_info=True, emit_update=False):
        return True

    def _save_mcp_computer_config(self, show_info=True):
        return True

    def _save_reminder_config(self, show_info=True, emit_update=True):
        return True

    def _save_configured_models(self, emit_update=True):
        return True

    def _screen_awareness_settings_data(self):
        return {}

    def _should_emit_model_selection_on_apply(self):
        return True

    def close(self):
        self.closed = True


class _ChatIntegrationApplyHarness(ChatIntegrationPageMixin, _ApplyHarness):
    def __init__(self):
        super().__init__()
        self._chat_integration_enabled = _SwitchStub(True)
        self._chat_integration_overlay_enabled = _SwitchStub(True)
        self._chat_integration_include_context = _SwitchStub(True)
        self._chat_integration_endpoint_input = QLineEdit(self)
        self._chat_integration_port_input = QLineEdit("38473", self)
        self._chat_integration_token_input = QLineEdit(self)
        self._chat_integration_preview = QWidget(self)


class _LanguageHarness(QWidget):
    from settings_window.settings_window import SettingsWindow

    _on_language_changed = SettingsWindow._on_language_changed

    def __init__(self):
        super().__init__()
        self._cfg = _ConfigStub()
        self._cfg.data["language"] = "en_US"
        self._cfg.save_result = False
        self._lang_combo = _ComboStub("zh_CN")


class _PickerHarness(QWidget):
    from settings_window.settings_window import SettingsWindow

    _save_model_picker_state = SettingsWindow._save_model_picker_state
    _set_character_favorite = SettingsWindow._set_character_favorite

    def __init__(self):
        super().__init__()
        self._cfg = _ConfigStub()
        self._cfg.data["model_picker_state"] = {
            "favorite_characters": ["kasumi"],
        }
        self._cfg.save_result = False
        self._picker_state = {
            "recent_characters": [],
            "favorite_characters": ["kasumi"],
            "recent_costumes": [],
            "favorite_costumes": [],
        }
        self.refreshes = []

    def _refresh_visible_character_favorites(self, character, favorite):
        self.refreshes.append((character, favorite))


class SettingsApplySaveSemanticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_live2d_behavior_save_emits_runtime_settings(self):
        harness = _BehaviorHarness()

        harness._save_live2d_behavior_config()

        self.assertTrue(harness._cfg.saved)
        self.assertEqual(1, len(harness.emitted_settings))
        self.assertEqual({
            "live2d_idle_actions_enabled": True,
            "live2d_random_actions_enabled": False,
            "live2d_head_tracking_enabled": True,
            "live2d_mutual_gaze_enabled": False,
            "emotion_behavior_enabled": True,
            "move_all_roles_together": True,
            "birthday_tray_notifications_enabled": False,
        }, harness.emitted_settings[0])

    def test_live2d_behavior_save_false_does_not_emit_runtime_settings(self):
        harness = _BehaviorHarness()
        harness._cfg.save_result = False

        with patch("settings_window.pages.behavior.InfoBar.error") as error_bar:
            self.assertIs(harness._save_live2d_behavior_config(), False)

        self.assertTrue(harness._cfg.saved)
        self.assertFalse(harness.emitted_settings)
        self.assertTrue(error_bar.called)

    def test_click_motion_profile_save_false_restores_active_profile(self):
        harness = _BehaviorHarness()
        harness._cfg.data["click_motion_active_profile"] = "previous"
        harness._cfg.save_result = False
        harness._click_motion_profile_combo = _ComboStub("next")
        item = {"click_motion_profile_name": "previous"}
        harness._selected_model_item = lambda: item

        with patch("settings_window.pages.behavior.InfoBar.error") as error_bar:
            result = harness._on_click_motion_profile_selected(0)

        self.assertIs(result, False)
        self.assertEqual("previous", harness._cfg.get("click_motion_active_profile"))
        self.assertEqual("previous", item["click_motion_profile_name"])
        self.assertTrue(error_bar.called)

    def test_attachment_retention_save_false_does_not_emit_runtime_settings(self):
        harness = _DataHarness()
        harness._cfg.save_result = False

        with patch("settings_window.pages.data.InfoBar.error") as error_bar:
            result = harness._on_attachment_retention_changed()

        self.assertIs(result, False)
        self.assertFalse(harness.emitted_settings)
        self.assertTrue(error_bar.called)

    def test_chat_database_import_blocks_when_chat_window_is_active(self):
        harness = _DataHarness()
        opened_dialog = False

        def mark_opened(*_args, **_kwargs):
            nonlocal opened_dialog
            opened_dialog = True
            return "", ""

        harness._get_data_open_file_name = mark_opened
        with (
            patch("bandori_chat.chat_runtime.chat_window_is_active", return_value=True),
            patch("settings_window.pages.data.InfoBar.warning") as warning_bar,
        ):
            harness._import_chat_database()

        self.assertFalse(opened_dialog)
        self.assertTrue(warning_bar.called)

    def test_apply_failure_does_not_emit_or_close(self):
        harness = _ApplyHarness()
        harness.fail_llm = True

        with patch("settings_window.settings_window.InfoBar.error") as error_bar:
            harness._on_apply()

        self.assertFalse(harness.closed)
        self.assertFalse(harness.settings_payloads)
        self.assertFalse(harness.model_payloads)
        self.assertEqual(0, harness.launches)
        self.assertFalse(harness._launched)
        self.assertTrue(error_bar.called)

    def test_apply_basic_config_save_false_does_not_emit_or_close(self):
        harness = _ApplyHarness()
        harness._cfg.save_result = False

        with patch("settings_window.settings_window.InfoBar.error") as error_bar:
            harness._on_apply()

        self.assertFalse(harness.closed)
        self.assertFalse(harness.settings_payloads)
        self.assertFalse(harness.model_payloads)
        self.assertEqual(0, harness.launches)
        self.assertFalse(harness._launched)
        self.assertTrue(error_bar.called)

    @patch("bandori_core.config_manager._native_config", None)
    @patch("settings_window.settings_window.is_startup_supported", return_value=False)
    def test_apply_llm_asr_and_basic_settings_without_native_config(self, _startup):
        from settings_window.settings_window import SettingsWindow

        catalog = Mock(characters=[], bands=[])
        catalog.get_character_band.return_value = catalog.get_default_costume.return_value = ""
        catalog.get_costumes.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            page = SettingsWindow(catalog, config_manager=ConfigManager(path), show_launch=False)
            try:
                page._on_nav_selected("llm")
                page._llm_model_id.setText("test-model")
                with (
                    patch("bandori_audio.asr_manager.ASRDeviceQuery.start"),
                    patch("bandori_audio.asr_manager.ASRMicrophoneQuery.start"),
                ):
                    page._on_nav_selected("asr")
                page._asr_enabled.setChecked(True)
                card = "vulkan:10de:27a0:0000:01:00.0"
                page._asr_device_combo.update_devices([(card, "Test GPU")])
                page._asr_device_combo.setCurrentIndex(page._asr_device_combo.findData(card))
                mic = "mic:usb"
                page._asr_microphone_combo.update_devices([(mic, "Test microphone")])
                page._asr_microphone_combo.setCurrentIndex(page._asr_microphone_combo.findData(mic))
                page._asr_language.setCurrentIndex(page._asr_language.findData("yue"))
                page._asr_insert_mode.setCurrentIndex(page._asr_insert_mode.findData("replace"))
                page._asr_streaming.setChecked(False)
                page._asr_auto_send.setChecked(True)
                page._asr_max_record_seconds.setValue(18)
                page._game_topmost_switch.setChecked(True)
                updates = []
                page.settings_changed.connect(updates.append)
                page._apply_btn.click()
                self.assertEqual(len(updates), 1)
                reloaded = ConfigManager(path)
                self.assertEqual(reloaded.get("llm_model_id"), "test-model")
                self.assertTrue(reloaded.get("asr_enabled"))
                self.assertEqual(reloaded.get("asr_device"), card)
                self.assertEqual(reloaded.get("asr_microphone"), mic)
                self.assertEqual(reloaded.get("asr_language"), "yue")
                self.assertEqual(reloaded.get("asr_insert_mode"), "replace")
                self.assertIs(reloaded.get("asr_streaming"), False)
                self.assertTrue(reloaded.get("asr_auto_send"))
                self.assertEqual(reloaded.get("asr_max_record_seconds"), 18)
                self.assertTrue(reloaded.get("game_topmost"))
            finally:
                page.close()
                page.deleteLater()

    def test_apply_success_still_emits_and_closes(self):
        harness = _ApplyHarness()

        harness._on_apply()

        self.assertTrue(harness.closed)
        self.assertEqual(1, len(harness.settings_payloads))
        self.assertEqual([("kasumi", "default")], harness.model_payloads)

    def test_apply_generates_chat_token_when_enabled_without_token(self):
        for token_input in ("", "   "):
            with self.subTest(token_input=token_input):
                harness = _ChatIntegrationApplyHarness()
                harness._chat_integration_token_input.setText(token_input)

                with patch("settings_window.settings_window.InfoBar.error") as error_bar:
                    harness._on_apply()

                error_bar.assert_not_called()
                self.assertTrue(harness._cfg.saved)
                self.assertTrue(harness.closed)
                token = harness._cfg.get("chat_integration_token")
                self.assertRegex(token, r"^[A-Za-z0-9_-]{24}$")
                self.assertEqual(token, harness._chat_integration_token_input.text())
                self.assertEqual(1, len(harness.settings_payloads))
                self.assertEqual(token, harness.settings_payloads[0]["chat_integration_token"])
                self.assertTrue(harness.settings_payloads[0]["chat_integration_enabled"])

    def test_chat_integration_save_preserves_token_unless_generation_is_needed(self):
        for enabled, token_input, expected_token in (
            (True, " existing-token ", "existing-token"),
            (False, "", ""),
        ):
            with self.subTest(enabled=enabled, token_input=token_input):
                harness = _ChatIntegrationApplyHarness()
                harness._chat_integration_enabled = _SwitchStub(enabled)
                harness._chat_integration_token_input.setText(token_input)

                result = harness._save_chat_integration_config(show_info=False, emit_update=True)

                self.assertIs(result, True)
                self.assertTrue(harness._cfg.saved)
                self.assertEqual(expected_token, harness._cfg.get("chat_integration_token"))
                self.assertEqual(expected_token, harness.settings_payloads[0]["chat_integration_token"])

    def test_generate_chat_token_can_be_saved_and_sent_to_runtime(self):
        harness = _ChatIntegrationApplyHarness()
        harness._chat_integration_token_input.setText("previous-token")

        with patch("settings_window.pages.chat_integration.InfoBar.success") as success_bar:
            harness._generate_chat_integration_token()

        token = harness._chat_integration_token_input.text()
        self.assertRegex(token, r"^[A-Za-z0-9_-]{24}$")
        self.assertNotEqual("previous-token", token)
        self.assertFalse(harness._cfg.saved)
        success_bar.assert_called_once()

        self.assertIs(harness._save_chat_integration_config(show_info=False, emit_update=True), True)
        self.assertTrue(harness._cfg.saved)
        self.assertEqual(token, harness._cfg.get("chat_integration_token"))
        self.assertEqual(token, harness.settings_payloads[0]["chat_integration_token"])

    def test_show_fps_is_preserved_when_display_page_was_not_opened(self):
        harness = _ApplyHarness()
        harness._cfg.data["show_fps"] = True

        harness._on_apply()

        self.assertTrue(harness._cfg.get("show_fps"))
        self.assertTrue(harness.settings_payloads[0]["show_fps"])

    def test_moc_framing_and_zoom_are_saved_and_sent_together(self):
        harness = _ApplyHarness()
        harness._moc_legacy_framing_enabled = True
        harness._live2d_scale = 108

        harness._on_apply()

        self.assertTrue(harness._cfg.get("moc_legacy_framing_enabled"))
        self.assertTrue(harness.settings_payloads[0]["moc_legacy_framing_enabled"])
        self.assertEqual(108, harness._cfg.get("live2d_scale"))
        self.assertEqual(108, harness.settings_payloads[0]["live2d_scale"])

    def test_show_fps_switch_is_saved_and_sent_to_running_pets(self):
        harness = _ApplyHarness()
        harness._cfg.data["show_fps"] = True
        harness._show_fps_switch = _SwitchStub(False)

        harness._on_apply()

        self.assertFalse(harness._cfg.get("show_fps"))
        self.assertFalse(harness.settings_payloads[0]["show_fps"])

    def test_music_bounce_is_preserved_when_display_page_was_not_opened(self):
        harness = _ApplyHarness()
        harness._cfg.data["music_bounce_enabled"] = True

        harness._on_apply()

        self.assertTrue(harness._cfg.get("music_bounce_enabled"))
        self.assertTrue(harness.settings_payloads[0]["music_bounce_enabled"])

    def test_music_bounce_switch_is_saved_and_sent_to_running_pets(self):
        harness = _ApplyHarness()
        harness._music_bounce_switch = _SwitchStub(True)

        harness._on_apply()

        self.assertTrue(harness._cfg.get("music_bounce_enabled"))
        self.assertTrue(harness.settings_payloads[0]["music_bounce_enabled"])

    def test_language_save_false_keeps_session_language_and_selector(self):
        harness = _LanguageHarness()
        applied_languages = []

        with (
            patch("settings_window.settings_window.current_language", return_value="en_US"),
            patch("settings_window.settings_window.set_language", side_effect=applied_languages.append),
            patch("settings_window.settings_window.InfoBar.error") as error_bar,
        ):
            result = harness._on_language_changed(1)

        self.assertIs(result, False)
        self.assertEqual(["zh_CN"], applied_languages)
        self.assertEqual("zh_CN", harness._cfg.get("language"))
        self.assertEqual("zh_CN", harness._lang_combo.itemData(0))
        self.assertTrue(error_bar.called)

    def test_character_favorite_save_false_restores_picker_state(self):
        harness = _PickerHarness()

        with patch("settings_window.settings_window.InfoBar.error") as error_bar:
            result = harness._set_character_favorite("ran", True)

        self.assertIs(result, False)
        self.assertEqual(["kasumi"], harness._picker_state["favorite_characters"])
        self.assertEqual(["kasumi"], harness._cfg.get("model_picker_state")["favorite_characters"])
        self.assertFalse(harness.refreshes)
        self.assertTrue(error_bar.called)


if __name__ == "__main__":
    unittest.main()
