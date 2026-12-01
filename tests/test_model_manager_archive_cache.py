import json
from pathlib import Path
from unittest.mock import patch

import pytest

from bandori_models import model_manager
from bandori_models.model_manager import ARCHIVE_SCAN_CACHE_NAME, ModelManager, VIRTUAL_SEP
from tests.test_native_assets import write_archive


def _archive_result(path: Path) -> dict:
    resolved = str(path.resolve())
    model_path = f"{resolved}{VIRTUAL_SEP}live_default/model.json"
    return {
        "character": path.stem,
        "costumes": [{"id": "live_default", "path": model_path, "format": "moc"}],
        "image_path": "",
        "model_paths": [(path.stem, "live_default", model_path)],
    }


def test_archive_scan_cache_is_reused_and_invalidated_by_file_changes(tmp_path):
    archive = tmp_path / "kasumi.zst"
    # A v1 Python index can satisfy a hit even if archive contents cannot be decoded.
    archive.write_bytes(b"old package")
    result = _archive_result(archive)
    key = str(archive.resolve())
    stat = archive.stat()
    record = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "result": result}
    index = tmp_path / ARCHIVE_SCAN_CACHE_NAME
    index.write_text(json.dumps({"version": 1, "archives": {key: record}}), encoding="utf-8")
    stamp = index.stat().st_mtime_ns

    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        cached = ModelManager()
        assert cached.get_model_json_path("kasumi", "live_default") == result["model_paths"][0][2]
        assert index.stat().st_mtime_ns == stamp

        write_archive(archive, {"new/model.json": b"{}"})
        cached.rescan()
        assert cached.get_model_json_path("kasumi", "new") == f"{key}::new/model.json"
        assert cached.get_model_json_path("kasumi", "live_default") == ""

    # The previous Python reader can consume the replacement created by Rust.
    persisted = ModelManager._cached_archive_scan_result(archive, ModelManager._load_archive_scan_cache(tmp_path))
    assert persisted["model_paths"] == [("kasumi", "new", f"{key}::new/model.json")]


def test_lightweight_scan_uses_disk_index_and_leaves_it_untouched(tmp_path):
    archive = tmp_path / "kasumi.zst"
    archive.write_bytes(b"incomplete archive")
    result = _archive_result(archive)
    result["image_path"] = f"{archive.resolve()}{VIRTUAL_SEP}character.png"
    stat = archive.stat()
    record = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "result": result}
    index = tmp_path / ARCHIVE_SCAN_CACHE_NAME
    index.write_text(json.dumps({"version": 1, "archives": {str(archive.resolve()): record}}), encoding="utf-8")
    before = index.read_bytes()

    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        manager = ModelManager(scan_models=False)
        assert manager._character_images["kasumi"] == result["image_path"]
        assert manager.get_costumes("kasumi") == [{"id": "default", "path": ""}]
        assert not manager._model_paths
        assert index.read_bytes() == before

        index.unlink()
        manager = ModelManager(scan_models=False)
        assert manager.get_costumes("kasumi") == [{"id": "default", "path": ""}]
        assert not manager._character_images.get("kasumi")
        assert not index.exists()


def test_native_catalog_and_compatibility_scan_produce_the_same_models(tmp_path):
    source = tmp_path / "models"
    loose = source / "custom" / "jacket"
    loose.mkdir(parents=True)
    (loose / "model.json").write_text('{"model":"base.moc","textures":["base.png"]}', encoding="utf-8")
    (loose / "base.moc").touch()
    (loose / "base.png").touch()
    write_archive(source / "custom.zst", {"jacket/model.json": b"{}", "hat/model.json": b"{}"})

    with patch.object(model_manager, "model_search_dirs", return_value=[source]):
        with patch.object(ModelManager, "_scan_compat", side_effect=AssertionError("unexpected Python fallback")):
            native = ModelManager()
        with patch.object(model_manager, "_asset_request", side_effect=RuntimeError("native library missing")):
            legacy = ModelManager()
    assert legacy.get_costumes("custom") == native.get_costumes("custom")
    assert legacy._model_paths == native._model_paths
    assert legacy._character_images == native._character_images


@pytest.mark.parametrize("bad_json", [True, False])
def test_damaged_disk_index_is_rebuilt_from_actual_archive(tmp_path, bad_json):
    archive = tmp_path / "kasumi.zst"
    write_archive(archive, {"casual/model.json": b"{}"})
    index = tmp_path / ARCHIVE_SCAN_CACHE_NAME
    stat = archive.stat()
    corrupt = _archive_result(archive)
    corrupt["image_path"] = str(tmp_path / "somewhere-else.png")
    key = str(archive.resolve())
    index.write_text("{" if bad_json else json.dumps({
        "version": 1, "archives": {key: {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "result": corrupt}}
    }), encoding="utf-8")

    with (
        patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]),
        patch.object(ModelManager, "_scan_compat", side_effect=AssertionError("native scan required")),
    ):
        manager = ModelManager()
    assert manager.get_model_json_path("kasumi", "casual") == f"{key}::casual/model.json"
    assert model_manager.ModelManager._load_archive_scan_cache(tmp_path)[key]["result"]["image_path"] == ""


def test_loose_models_work_without_a_native_library(tmp_path):
    loose = tmp_path / "角色" / "春"
    loose.mkdir(parents=True)
    (loose / "model.json").write_text('{"model":"model.moc","textures":["texture.png"]}', encoding="utf-8")
    (loose / "model.moc").touch()
    (loose / "texture.png").touch()
    with (
        patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]),
        patch("bandori_models.native_assets._load_library", side_effect=RuntimeError("library unavailable")),
    ):
        manager = ModelManager()
        assert manager.get_model_json_path("角色", "春") == str((loose / "model.json").resolve())
        assert ModelManager(scan_models=False).get_costumes("角色") == [{"id": "default", "path": ""}]
    assert not (tmp_path / ARCHIVE_SCAN_CACHE_NAME).exists()
