import json
from pathlib import Path
from unittest.mock import patch

import pytest

from bandori_models import model_manager
from bandori_models.model_manager import ARCHIVE_SCAN_CACHE_NAME, ModelManager
from bandori_models.zst_model_archive import VIRTUAL_SEP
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

    persisted = json.loads(index.read_text(encoding="utf-8"))["archives"][key]["result"]
    assert persisted["model_paths"] == [["kasumi", "new", f"{key}::new/model.json"]]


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


def test_native_catalog_prefers_archive_and_requires_library(tmp_path):
    source = tmp_path / "models"
    loose = source / "custom" / "jacket"
    loose.mkdir(parents=True)
    (loose / "model.json").write_text('{"model":"base.moc","textures":["base.png"]}', encoding="utf-8")
    (loose / "base.moc").touch()
    (loose / "base.png").touch()
    write_archive(source / "custom.zst", {"jacket/model.json": b"{}", "hat/model.json": b"{}"})

    with patch.object(model_manager, "model_search_dirs", return_value=[source]):
        native = ModelManager()
        assert {item["id"] for item in native.get_costumes("custom")} == {"hat", "jacket"}
        for costume in ("hat", "jacket"):
            assert native.get_model_json_path("custom", costume) == f"{(source / 'custom.zst').resolve()}::{costume}/model.json"
        with patch.object(model_manager, "_asset_request", side_effect=RuntimeError("native library missing")):
            with pytest.raises(RuntimeError, match="native library missing"):
                ModelManager()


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

    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        manager = ModelManager()
    assert manager.get_model_json_path("kasumi", "casual") == f"{key}::casual/model.json"
    assert json.loads(index.read_text(encoding="utf-8"))["archives"][key]["result"]["image_path"] == ""


def test_native_catalog_handles_loose_models(tmp_path):
    loose = tmp_path / "角色" / "春"
    loose.mkdir(parents=True)
    (loose / "model.json").write_text('{"model":"model.moc","textures":["texture.png"]}', encoding="utf-8")
    (loose / "model.moc").touch()
    (loose / "texture.png").touch()
    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        manager = ModelManager()
        assert manager.get_model_json_path("角色", "春") == str((loose / "model.json").resolve())
        assert ModelManager(scan_models=False).get_costumes("角色") == [{"id": "default", "path": ""}]
    assert not (tmp_path / ARCHIVE_SCAN_CACHE_NAME).exists()


def test_failed_rescan_preserves_the_entire_published_catalog(tmp_path):
    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        manager = ModelManager(discover_models=False)
        manager._model_paths[("old", "a")] = "original"
        manager._characters["old"] = {"display": "Original"}
        manager._bands = [{"id": "old-band"}]
        with patch.object(model_manager, "_asset_request", side_effect=RuntimeError("catalog failed")):
            with pytest.raises(RuntimeError, match="catalog failed"):
                manager.rescan()
        assert manager.get_model_json_path("old", "a") == "original"
        assert manager.get_display_name("old") == "Original"
        assert manager.bands == [{"id": "old-band"}]
