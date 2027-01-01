"""VRM discovery/import, metadata and native MToon regressions."""
import json
import os
import struct
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from bandori_models import custom_model_import as importer
from bandori_models import model_manager
from bandori_models.vrm_manifest import read_vrm_manifest, read_vrm_settings, vrm_capabilities

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "native/pet_backend/crates/pet-vrm/tests/fixtures"


@pytest.mark.parametrize("version", [0, 1])
def test_import_vrm_scan_format_motions_and_expressions(tmp_path, version):
    models = tmp_path / "models"
    source = tmp_path / "角色.vrm"

    def add_custom_expression(data):
        extensions = data["extensions"]
        if version == 0:
            extensions["VRM"]["blendShapeMaster"]["blendShapeGroups"].append({
                "presetName": "unknown", "name": "自定义", "binds": [],
            })
        else:
            extensions["VRMC_vrm"]["expressions"].setdefault("custom", {})["自定义"] = {}

    _rewrite_glb(FIXTURES / f"minimal-vrm{version}.vrm", source, add_custom_expression)
    (tmp_path / "wave.vrma").write_bytes(b"external motion")
    sidecar = source.with_suffix(".pet.json")
    assert read_vrm_settings(source) == {}
    settings = {"motions": {"Wave": "wave.vrma", "招手": "wave.vrma"}, "scale": 1.25}
    sidecar.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    assert read_vrm_settings(source) == settings
    abilities = vrm_capabilities(source)
    assert abilities["motions"] == {
        "Idle": [], "Wave": "wave.vrma", "LookAround": [], "Thinking": [],
        "Relax": [], "Blush": [], "招手": "wave.vrma",
    }
    assert list(abilities["motions"]) == ["Idle", "Wave", "LookAround", "Thinking", "Relax", "Blush", "招手"]
    assert abilities["extensions"] == read_vrm_manifest(source)["extensions"]
    with patch.object(importer, "MODELS_DIR", models):
        assert importer.import_from_vrm(str(source), "测试VRM") == ("测试VRM", ["default"])
    assert (models / "测试VRM/default/wave.vrma").read_bytes() == b"external motion"
    with patch.object(model_manager, "MODELS_DIR", models), patch.object(model_manager, "BUNDLED_MODELS_DIR", models):
        manager = model_manager.ModelManager()
        assert manager.get_model_format("测试VRM", "default") == "vrm"
        assert model_manager.has_valid_model_directory(models / "测试VRM")
        from settings_window.workers import ModelDetailMetadataWorker

        results = []
        worker = ModelDetailMetadataWorker(manager, {"character": "测试VRM", "costume": "default"})
        worker.metadata_loaded.connect(results.append)
        worker.run()
        assert len(results) == 1
        assert results[0]["motions"] == sorted(abilities["motions"])
        assert results[0]["expressions"] == ["joy" if version == 0 else "happy", "自定义"]
        installed = Path(manager.get_model_json_path("测试VRM", "default"))
        installed.with_suffix(".pet.json").unlink()
        assert manager.get_motion_names("测试VRM", "default") == sorted(set(abilities["motions"]) - {"招手"})


@pytest.mark.parametrize(("settings", "error"), [
    ('{"motions": []}', "VRM settings/motions must be objects"),
    ('{"motions": {"Wave": null}}', "VRM motion paths must be strings"),
])
def test_invalid_sidecar_rejected_by_metadata_discovery_and_import(tmp_path, monkeypatch, settings, error):
    models = tmp_path / "models"
    source = models / "Broken" / "default" / "Avatar.vrm"
    source.parent.mkdir(parents=True)
    source.write_bytes((FIXTURES / "minimal-vrm1.vrm").read_bytes())
    source.with_suffix(".pet.json").write_text(settings, encoding="utf-8")
    monkeypatch.setattr(model_manager, "MODELS_DIR", models)
    monkeypatch.setattr(model_manager, "BUNDLED_MODELS_DIR", models)
    monkeypatch.setattr(importer, "MODELS_DIR", models)

    with pytest.raises(ValueError, match=error):
        vrm_capabilities(source)
    assert not model_manager.has_valid_model_directory(models / "Broken")
    assert model_manager.ModelManager().get_costumes("Broken") == []
    with pytest.raises(importer.CustomModelImportError, match="bad_model_json") as failure:
        importer.import_from_vrm(str(source), "Import")
    assert failure.value.params["detail"] == error


def test_manifest_missing_file_keeps_os_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_vrm_manifest(tmp_path / "missing.vrm")


def test_vrm_import_rejects_truncated_container_and_escaping_motion(tmp_path):
    source = tmp_path / "broken.vrm"
    source.write_bytes(b"glTF")
    with pytest.raises(importer.CustomModelImportError, match="bad_model_json"):
        importer.import_from_vrm(str(source), "Broken")
    source.write_bytes((FIXTURES / "minimal-vrm0.vrm").read_bytes())
    source.with_suffix(".pet.json").write_text('{"motions":{"Escape":"../secret.vrma"}}')
    with pytest.raises(importer.CustomModelImportError, match="unsafe_resource_path"):
        importer.import_from_vrm(str(source), "Unsafe")
    source.write_bytes(source.read_bytes()[:-4])
    with pytest.raises(ValueError, match="header"):
        read_vrm_manifest(source)


def test_vrm_zip_import_preserves_nested_motion_resources(tmp_path, monkeypatch):
    models = tmp_path / "models"
    monkeypatch.setattr(importer, "MODELS_DIR", models)
    archive = tmp_path / "avatar.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as handle:
        handle.write(FIXTURES / "minimal-vrm1.vrm", "costume/Avatar.vrm")
        handle.writestr("costume/Avatar.pet.json", '{"motions":{"Wave":"motions/wave.vrma"}}')
        handle.writestr("costume/motions/wave.vrma", b"motion")
    assert importer.import_from_zip(archive, "VRM", "") == ("VRM", ["costume"])
    installed = models / "VRM" / "costume"
    assert (installed / "motions" / "wave.vrma").read_bytes() == b"motion"
    assert (installed / "Avatar.vrm").read_bytes() == (FIXTURES / "minimal-vrm1.vrm").read_bytes()


def test_vrm_file_picker_and_format_badge():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QWidget
    from settings_window.widgets import CostumeItem, CustomModelImportDialog
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    dialog = CustomModelImportDialog(parent)
    dialog._set_source("C:/avatars/POPY.vrm", "vrm")
    assert dialog.source_kind == "vrm" and dialog.display_name == "POPY"
    item = CostumeItem("default", "POPY", model_format="vrm")
    item.resize(300, 40)
    assert item._format_badge.text() == "VRM"
    assert not item._format_badge.isHidden()
    assert item._has_format_badge
    item.deleteLater()
    dialog.deleteLater()
    parent.deleteLater()
    app.processEvents()


def _rewrite_glb(source, path, change):
    data = source.read_bytes()
    length = struct.unpack_from("<I", data, 12)[0]
    manifest = json.loads(data[20:20 + length])
    change(manifest)
    encoded = json.dumps(manifest).encode()
    encoded += b" " * (-len(encoded) % 4)
    binary = data[20 + length:]
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 20 + len(encoded) + len(binary))
                     + struct.pack("<I4s", len(encoded), b"JSON") + encoded + binary)


def test_native_mtoon_emission_changes_rendered_pixels(tmp_path):
    from bandori_core.native_pet import native_executable
    from PIL import Image, ImageStat
    try:
        binary = native_executable(ROOT)
    except FileNotFoundError:
        pytest.skip("native build required")
    colors = []
    for emissive in (False, True):
        model = tmp_path / f"emission-{emissive}.vrm"
        def change(data):
            material = data["extensions"]["VRM"]["materialProperties"][0]
            material["vectorProperties"]["_EmissionColor"] = [0, 0, int(emissive), 1]
        _rewrite_glb(FIXTURES / "minimal-vrm0.vrm", model, change)
        output = model.with_suffix(".png")
        run = subprocess.run([str(binary), "--render-preview", str(model), "--output", str(output)],
                             capture_output=True, timeout=30)
        assert run.returncode == 0, run.stderr.decode(errors="replace")
        with Image.open(output) as image:
            assert image.getchannel("A").getextrema() == (0, 255)
            colors.append(ImageStat.Stat(image.convert("RGB"), mask=image.getchannel("A")).mean)
    assert colors[1][2] > colors[0][2] + 100
