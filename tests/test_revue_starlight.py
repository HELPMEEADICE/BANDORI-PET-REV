import io
import json
import os
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from bandori_audio.tts_manager import TTSRequestWorker
from bandori_models.collections_data import CROSSOVER, REVUE_PACKS, is_revue
from bandori_models.model_manager import ModelManager
from settings_window.settings_window import SettingsWindow
from settings_window.pages.download_manager import DownloadManagementPageMixin, discover_download_model_sources
from tests.test_native_assets import write_archive
from settings_window.workers import ModelPackageDownloadWorker

ROOT = Path(__file__).resolve().parents[1]


def test_school_cast_and_local_resources():
    outfits = json.loads((ROOT / "revue_starlight_outfit.json").read_bytes())["characters"]
    schools = json.loads((ROOT / "revue_starlight_band.json").read_bytes())["bands"]
    cast = [key for school in schools for key in school["characters"]]
    assert len(cast) == len(set(cast)) == 32
    assert set(cast) == outfits.keys() == REVUE_PACKS.keys()
    assert len(set(REVUE_PACKS.values())) == 32
    assert all(name.isalpha() and name.isascii() and name.islower() for name in REVUE_PACKS.values())
    assert sum(len(item["costumes"]) for item in outfits.values()) == 1019
    mgr = ModelManager(discover_models=False)
    for key in cast:
        assert is_revue(key)
        assert mgr.get_display_name(key) == outfits[key]["display"]
        assert mgr.has_advanced_roleplay(key)
        worker = TTSRequestWorker(0, 0, "", key, {})
        with wave.open(worker._reference_audio_path()) as audio:
            assert audio.getnchannels() == 1
            assert 3 <= audio.getnframes() / audio.getframerate() <= 10


def test_japanese_reference_text_follows_reference_audio():
    folder = ROOT / "revue_starlight_audio_reference"
    sources = json.loads((folder / "sources.json").read_bytes())
    dialog = json.loads((folder / "dialog.json").read_bytes())
    assert dialog.keys() == sources.keys() == REVUE_PACKS.keys()
    for key, line in dialog.items():
        assert line.strip()
        worker = TTSRequestWorker(0, 0, "", key, {})
        assert worker._reference_prompt_text("Japanese") == line
        assert worker._reference_prompt_text("Chinese") == ""
    worker = TTSRequestWorker(0, 0, "", "rui", {"tts_reference_character": "rs_204"})
    assert Path(worker._reference_audio_path()) == folder / "rs_204.wav"
    assert worker._reference_prompt_text("ja") == dialog["rs_204"]


def test_wizard_keeps_crossover_costumes_in_base_packages():
    base = json.loads((ROOT / "outfit.json").read_bytes())["characters"]
    expected = SettingsWindow._expected_model_package_keys(None)
    assert set(expected) == set(base)
    assert not any(map(is_revue, expected))
    collab = [key for key, item in base.items() for cid in item["costumes"] if cid.startswith("relive_")]
    assert len(collab) == 15
    assert set(collab) == CROSSOVER


def test_crossover_packages_can_update_with_relive_costumes_installed():
    page = DownloadManagementPageMixin()
    page._model_manager = ModelManager(discover_models=False)
    with patch.object(page._model_manager, "get_costumes", return_value=[{"id": "relive_stage"}]):
        for key in CROSSOVER:
            entry = {"character": key, "archives": [Path("models") / f"{key}.zst"]}
            assert page._download_manager_action(entry) == "update"


def test_package_routes(tmp_path):
    root = tmp_path / "models"
    root.mkdir()
    for key, folder in [("kasumi", "models"), ("ran", "models")]:
        worker = ModelPackageDownloadWorker([key], root)
        payload = bytes.fromhex("28 b5 2f fd")
        response = io.BytesIO(payload)
        response.headers = {"Content-Length": str(len(payload))}
        with patch("urllib.request.urlopen", return_value=response) as request:
            assert worker._download_one(key) == "downloaded"
        url = request.call_args.args[0].full_url
        assert url.endswith(f"/{folder}/{key}.zst")
        assert "modelscope.cn" in url
        target = tmp_path / folder / f"{key}.zst"
        assert target.read_bytes() == payload
        response = io.BytesIO(b"<html>")
        response.headers = {"Content-Length": "6"}
        with patch("urllib.request.urlopen", return_value=response), pytest.raises(RuntimeError, match="Invalid"):
            ModelPackageDownloadWorker([key], root, overwrite=True)._download_one(key)
        assert target.read_bytes() == payload
        assert not target.with_suffix(".zst.part").exists()


@pytest.mark.parametrize("key,name", [("rs_101", "karen"), ("rs_204", "rui")])
def test_revue_download_and_update(tmp_path, key, name):
    base = tmp_path / "models"
    base.mkdir()
    original = base / f"{name}.zst"
    original.write_bytes(b"base")
    target = tmp_path / "revue_starlight_models" / original.name
    entry = dict(character=key, archives=[], folders=[], catalogued=True)
    page = DownloadManagementPageMixin()
    assert page._download_manager_action(entry) == "download"
    payload = bytes.fromhex("28 b5 2f fd")
    response = io.BytesIO(payload)
    response.headers = {"Content-Length": str(len(payload))}
    worker = ModelPackageDownloadWorker([key], base)
    with patch("urllib.request.urlopen", return_value=response) as request:
        assert worker._download_one(key) == "downloaded"
    assert request.call_args.args[0].full_url == (
        "https://modelscope.cn/datasets/HELPMEEADICE/Revue-Starlight-Live2D/"
        f"resolve/master/models/{name}.zst?view=false"
    )
    assert worker._download_one(key) == "skipped"
    entry["archives"] = [target]
    assert page._download_manager_action(entry) == "update"
    worker = ModelPackageDownloadWorker([key], base, overwrite=True)
    response = io.BytesIO(b"<html>")
    response.headers = {"Content-Length": "6"}
    with patch("urllib.request.urlopen", return_value=response), pytest.raises(RuntimeError, match="Invalid"):
        worker._download_one(key)
    assert target.read_bytes() == payload
    assert not target.with_suffix(".zst.part").exists()
    assert original.read_bytes() == b"base"


def test_same_given_names_are_isolated_by_collection(tmp_path):
    base, dlc = tmp_path / "models", tmp_path / "revue_starlight_models"
    base.mkdir()
    dlc.mkdir()
    for name in ("maya", "rui"):
        write_archive(base / f"{name}.zst", {"casual/model.json": b"{}"})
        write_archive(dlc / f"{name}.zst", {"character.png": name.encode(), "stage/model.model3.json": b"{}"})
    sources = discover_download_model_sources([base, dlc])
    with patch("bandori_models.model_manager.model_search_dirs", return_value=[base, dlc]):
        manager = ModelManager()
    for name, key in (("maya", "rs_105"), ("rui", "rs_204")):
        assert sources[key]["archives"] == [dlc / f"{name}.zst"]
        assert sources[name]["archives"] == [base / f"{name}.zst"]
        assert manager.get_character_image_data(key) == name.encode()
        assert manager.get_model_json_path(key, "stage")
        assert not manager.get_model_json_path(key, "casual")
        assert manager.get_model_json_path(name, "casual")
        assert not manager.get_model_json_path(name, "stage")


def test_download_theme_switch_reuses_rows_and_progress(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = SettingsWindow(ModelManager(discover_models=False))
    try:
        window._ensure_page("download_management")
        window._current_page = "download_management"
        window._download_manager_loaded = True
        entries = [
            entry for entry in window._download_manager_entries({})
            if entry["character"] in ("kasumi", "rs_101")
        ]
        window._populate_download_management_page(entries)
        window._render_download_manager_batch(window._download_manager_render_generation)
        row = window._download_manager_rows["rs_101"]
        row["progress"].setValue(47)
        row["button"].setEnabled(False)
        layout = window._download_manager_list_layout
        assert layout.itemAt(0).widget() is window._download_sections["bandori"]
        with patch.object(window, "_refresh_download_management_page") as refresh:
            window._brand.click()
            refresh.assert_not_called()
        assert window._download_manager_loaded
        assert layout.itemAt(0).widget() is window._download_sections["revue"]
        assert window._download_manager_rows["rs_101"] is row
        assert row["progress"].value() == 47
        assert not row["button"].isEnabled()
        archive = tmp_path / "revue_starlight_models" / "karen.zst"
        archive.parent.mkdir()
        archive.touch()
        assert "0/2" in window._download_manager_summary.text()
        with patch("settings_window.pages.download_manager.MODELS_DIR", tmp_path / "models"):
            window._mark_download_manager_card_complete("rs_101")
            window._mark_download_manager_card_complete("rs_101")
        assert "1/2" in window._download_manager_summary.text()
        assert row["entry"]["archives"] == [archive]
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_picker_switch_keeps_mixed_desktop_and_blocks_stale_costumes():
    app = QApplication.instance() or QApplication([])
    mgr = ModelManager(discover_models=False)
    for key, costume in [("kasumi", "live_default"), ("rs_101", "1010001")]:
        mgr._model_paths[key, costume] = f"{key}/{costume}/model.json"
        mgr._characters[key]["costumes"] = [{"id": costume, "path": mgr._model_paths[key, costume]}]
    mgr._bands.clear()
    mgr._parse_band_json()
    window = SettingsWindow(mgr, "kasumi", "live_default")
    try:
        window._add_model_from_list()
        assert [card._band_id for card in window._selection_cards] == ["poppin_party"]
        window._on_char_selected("kasumi")
        assert window._brand.width() == 24
        assert not window._brand.text()
        window._brand.click()
        assert [card._band_id for card in window._selection_cards] == ["rs_school_0"]
        window._on_costume_clicked(None, "live_default")
        assert len(window._configured_models) == 1
        window._character_search.setText("karen")
        assert [card._char_key for card in window._selection_cards] == ["rs_101"]
        window._on_char_selected("rs_101")
        window._on_costume_clicked(window._costume_buttons[0], "1010001")
        assert [item["character"] for item in window._configured_models] == ["kasumi", "rs_101"]
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_theme_switch_updates_brand_except_about_and_survives_restart(tmp_path):
    from bandori_core.config_manager import ConfigManager
    from bandori_models.collections_data import revue_theme_enabled
    from bandori_ui.collection_icon import collection_icon

    app = QApplication.instance() or QApplication([])
    config_path = tmp_path / "config.json"
    config = ConfigManager(config_path)
    manager = ModelManager(discover_models=False)
    window = SettingsWindow(manager, config_manager=config)
    updates = []
    window.settings_changed.connect(updates.append)
    try:
        base_title = window.windowTitle()
        base_icon = window.windowIcon().pixmap(24, 24).toImage()
        window._brand.click()
        assert updates == [{"revue_theme": True}]
        assert "Revue Starlight" in window.windowTitle()
        assert window.windowIcon().pixmap(24, 24).toImage() != base_icon
        assert not window._brand.icon().isNull()
        assert collection_icon(True, dark=True).pixmap(24, 24).toImage() != collection_icon(True).pixmap(24, 24).toImage()
        window._on_nav_selected("about")
        about = window._ensure_page("about")
        about.ensurePolished()
        assert about.palette().window().color() == window._page_stack.palette().window().color()
        assert window.windowTitle() == base_title
        assert window.windowIcon().pixmap(24, 24).toImage() == base_icon
        window._on_nav_selected("characters")
        assert "Revue Starlight" in window.windowTitle()
        assert len(updates) == 1
        config.set("revue_theme", True)
        assert config.save()
        assert revue_theme_enabled(ConfigManager(config_path), "kasumi")
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
