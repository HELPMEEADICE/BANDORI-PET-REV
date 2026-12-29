import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from settings_window.model_detail import ModelDetailMixin, merge_model_entry
from settings_window.settings_window import SettingsWindow


class _FakeWidget:
    def clear(self):
        pass

    def show(self):
        pass

    def hide(self):
        pass

    def setText(self, _text):
        pass

    def setPixmap(self, _pixmap):
        pass

    def size(self):
        return None


class _FakeModelManager:
    characters = ["kasumi"]

    def get_character_band(self, _character):
        return "poppin_party"

    def get_display_name(self, character):
        return character

    def get_costume_display_name(self, _character, costume):
        return costume

    def get_band_display_name(self, band):
        return band

    def get_character_image_path(self, _character):
        return ""

    def get_character_image_data(self, _character):
        return b""

    def get_motion_names(self, _character, _costume):
        raise AssertionError("model metadata must not be loaded during list selection")


class _FakeConfig:
    def __init__(self):
        self.save_count = 0
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def save(self):
        self.save_count += 1
        return True


class _CountingImageModelManager(_FakeModelManager):
    def __init__(self):
        self.path_reads = 0
        self.data_reads = 0

    def get_character_image_path(self, _character):
        self.path_reads += 1
        return ""

    def get_character_image_data(self, _character):
        self.data_reads += 1
        return b""


class SettingsModelListResponsivenessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_show_model_detail_defers_slow_metadata_loading(self):
        window = SettingsWindow.__new__(SettingsWindow)
        window._model_manager = _FakeModelManager()
        window._configured_models = [{"character": "kasumi", "costume": "live_default"}]
        window._selected_list_character = "kasumi"
        window._selecting_model = True
        window._selection_scroll = _FakeWidget()
        window._selection_grid_widget = _FakeWidget()
        window._selection_back_btn = _FakeWidget()
        window._selection_title = _FakeWidget()
        window._selection_subtitle = _FakeWidget()
        window._model_detail_widget = _FakeWidget()
        window._detail_name = _FakeWidget()
        window._detail_costume = _FakeWidget()
        window._detail_band = _FakeWidget()
        window._detail_image = _FakeWidget()
        window._clear_selection_cards = lambda: None
        window._set_character_tools_visible = lambda _visible: None
        window._set_model_detail_metadata_loading = lambda: None

        queued = []
        image_queued = []
        window._queue_model_detail_metadata_load = lambda item: queued.append(dict(item))
        window._queue_model_detail_image_load = lambda character: image_queued.append(character)
        window._load_detail_character_pixmap = lambda _character: self.fail(
            "character image must not be decoded synchronously while opening settings"
        )
        window._populate_default_motion_combo = lambda item: window._model_manager.get_motion_names(item["character"], item["costume"])
        window._populate_default_expression_combo = lambda _item: None
        window._populate_click_motion_combos = lambda _item: None
        window._reload_click_motion_profiles = lambda select_name="": None

        window._show_model_detail()

        self.assertEqual([{"character": "kasumi", "costume": "live_default"}], queued)
        self.assertEqual(["kasumi"], image_queued)

    def test_rapid_metadata_requests_start_only_latest_load(self):
        class FakeTimer:
            def __init__(self):
                self.start_intervals = []

            def start(self, interval):
                self.start_intervals.append(interval)

            def stop(self):
                pass

        window = SettingsWindow.__new__(SettingsWindow)
        window._model_detail_metadata_request_id = 0
        timer = FakeTimer()
        window._model_detail_metadata_timer = timer
        started = []
        window._start_model_detail_metadata_load = lambda item: started.append(dict(item))

        first = {"character": "kasumi", "costume": "live_default"}
        second = {"character": "arisa", "costume": "school_winter"}
        third = {"character": "tae", "costume": "casual"}

        window._queue_model_detail_metadata_load(first)
        window._queue_model_detail_metadata_load(second)
        window._queue_model_detail_metadata_load(third)

        self.assertEqual([], started)
        self.assertEqual([120, 120, 120], timer.start_intervals)
        self.assertEqual(3, window._model_detail_metadata_request_id)

        window._flush_queued_model_detail_metadata_load()

        self.assertEqual([third], started)

    def test_model_list_selection_saves_picker_state_once(self):
        window = SettingsWindow.__new__(SettingsWindow)
        cfg = _FakeConfig()
        window._cfg = cfg
        window._model_manager = _FakeModelManager()
        window._configured_models = [{"character": "kasumi", "costume": "live_default"}]
        window._picker_state = {
            "recent_characters": [],
            "favorite_characters": [],
            "recent_costumes": [],
            "favorite_costumes": [],
        }
        window._activate_char_page_for_model_list = lambda: None
        window._refresh_model_list = lambda: None
        window._show_model_detail = lambda: None

        window._select_model_list_item("kasumi")

        self.assertEqual(1, cfg.save_count)

    def test_model_list_selection_updates_selection_without_rebuilding_rows(self):
        window = SettingsWindow.__new__(SettingsWindow)
        window._cfg = _FakeConfig()
        window._model_manager = _FakeModelManager()
        window._configured_models = [{"character": "kasumi", "costume": "live_default"}]
        window._picker_state = {
            "recent_characters": [],
            "favorite_characters": [],
            "recent_costumes": [],
            "favorite_costumes": [],
        }
        window._activate_char_page_for_model_list = lambda: None
        window._show_model_detail = lambda: None
        window._refresh_model_list = lambda: self.fail("selection must not rebuild model list rows")
        updated = []
        window._update_model_list_selection = lambda: updated.append(True)

        window._select_model_list_item("kasumi")

        self.assertEqual([True], updated)

    def test_missing_detail_character_image_is_not_cached(self):
        window = SettingsWindow.__new__(SettingsWindow)
        manager = _CountingImageModelManager()
        window._model_manager = manager
        window._detail_image_pixmap_cache = {}

        self.assertIsNone(window._load_detail_character_pixmap("kasumi"))
        self.assertIsNone(window._load_detail_character_pixmap("kasumi"))

        self.assertEqual(2, manager.path_reads)
        self.assertEqual(2, manager.data_reads)

    def test_detail_character_image_cache_is_bounded(self):
        window = SettingsWindow.__new__(SettingsWindow)
        window._detail_image_pixmap_cache = {}

        for index in range(12):
            window._cache_detail_character_pixmap(f"character-{index}", object())

        self.assertEqual(8, len(window._detail_image_pixmap_cache))
        self.assertEqual(
            [f"character-{index}" for index in range(4, 12)],
            list(window._detail_image_pixmap_cache),
        )

    def test_apply_emits_model_selection_as_final_fallback(self):
        window = SettingsWindow.__new__(SettingsWindow)
        window._current_char = "kasumi"
        window._selected_costume = "live_default"

        self.assertTrue(window._should_emit_model_selection_on_apply())


class _DetailPanel(ModelDetailMixin, QWidget):
    def __init__(self):
        super().__init__()
        self._init_model_detail_loads()
        self._model_detail_widget = self
        self._detail_image = QLabel(self)
        self._model_manager = self._cfg = None
        self._retired_settings_workers = []


class _ManualWorker(QThread):
    image_loaded = Signal(dict)
    metadata_loaded = Signal(dict)
    error = Signal(str)

    def __init__(self, _manager, selection, *args, parent, **kwargs):
        super().__init__(parent)
        self.selection = selection

    def start(self):
        # Complete on demand to reproduce a slow archive read deterministically.
        pass


def test_slow_detail_workers_only_start_latest_selection_and_reject_retired_signals(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("settings_window.model_detail.ModelDetailImageWorker", _ManualWorker)
    monkeypatch.setattr("settings_window.model_detail.ModelDetailMetadataWorker", _ManualWorker)
    panel = _DetailPanel()
    panel.show()
    app.processEvents()

    def select(character, costume):
        item = {"character": character, "costume": costume}
        panel._selected_list_character = character
        panel._configured_models = [item]
        panel._queue_model_detail_image_load(character)
        panel._queue_model_detail_metadata_load(item)
        panel._model_detail_metadata_timer.stop()
        panel._flush_queued_model_detail_metadata_load()

    try:
        select("a", "winter")
        image = panel._model_detail_image_worker
        metadata = panel._model_detail_metadata_worker
        select("b", "spring")
        select("c", "summer")
        select("a", "winter")
        assert len(panel.findChildren(_ManualWorker)) == 2
        # Even an old signal carrying the same character and costume is stale.
        metadata.metadata_loaded.emit({"character": "a", "costume": "winter", "motions": [], "expressions": []})
        assert "click_motion_actions" not in panel._selected_model_item()
        select("d", "autumn")
        image.finished.emit()
        metadata.finished.emit()
        assert panel._model_detail_image_worker.selection == "d"
        assert panel._model_detail_metadata_worker.selection == {"character": "d", "costume": "autumn"}
        select("e", "spring")
        panel._cancel_model_detail_loads()
        panel._model_detail_image_worker.finished.emit()
        panel._model_detail_metadata_worker.finished.emit()
        assert panel._model_detail_image_worker is panel._model_detail_metadata_worker is None
        assert not panel._model_detail_metadata_timer.isActive()
    finally:
        panel.close()
        panel.deleteLater()


def test_model_replacement_preserves_only_applicable_actions():
    previous = {
        "character": "a", "costume": "live", "window_x": 23, "pixel_window_placement": {"x": 9},
        "pet_mode": "pixel", "default_motion": "wave", "click_motion_actions": {"head": {}}, "extension": 1,
    }
    new = dict(character="a", costume="live", pet_mode="live2d", default_motion="", click_motion_actions={})
    assert merge_model_entry(previous, new) == previous
    for update in ({"costume": "school"}, {"character": "b"}):
        merged = merge_model_entry(previous, {**new, **update})
        assert merged["window_x"] == 23 and merged["pixel_window_placement"] == {"x": 9}
        assert merged["pet_mode"] == "pixel" and merged["extension"] == 1
        assert not merged["default_motion"] and not merged["click_motion_actions"]
    assert previous["default_motion"] == "wave"


if __name__ == "__main__":
    unittest.main()
