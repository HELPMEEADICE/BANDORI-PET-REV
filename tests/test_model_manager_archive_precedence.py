import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

import bandori_models.model_manager as model_manager
from bandori_models.model_manager import ModelManager
from tests.test_native_assets import write_archive


class ModelManagerArchivePrecedenceTest(unittest.TestCase):
    @staticmethod
    def _write_dir_model(models: Path, character: str, costume: str = "default"):
        costume_dir = models / character / costume
        costume_dir.mkdir(parents=True)
        (costume_dir / "base.moc").write_bytes(b"moc")
        (costume_dir / "base.png").write_bytes(b"png")
        model_json = costume_dir / "model.json"
        model_json.write_text('{"model": "base.moc", "textures": ["base.png"]}', encoding="utf-8")
        return str(model_json.resolve())

    def test_unrecognized_same_name_folder_does_not_hide_archive(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            models.mkdir()

            character_dir = models / "arisa"
            (character_dir / "default" / "parts").mkdir(parents=True)
            (character_dir / "default" / "parts" / "base.json").write_text(
                '{"model": "base.moc", "textures": ["base.png"]}',
                encoding="utf-8",
            )
            archive_path = models / "arisa.zst"
            write_archive(archive_path, {"model.json": b"{}"})
            archive_model_path = f"{archive_path.resolve()}::model.json"

            with (
                patch.object(model_manager, "MODELS_DIR", models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", root / "missing-band.json"),
            ):
                manager = ModelManager()

            self.assertEqual(["default"], [item["id"] for item in manager.get_costumes("arisa")])
            self.assertEqual(archive_model_path, manager.get_model_json_path("arisa", "default"))

    def test_same_name_folder_and_archive_costumes_are_merged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            models.mkdir()

            dir_model_path = self._write_dir_model(models, "mutsumi", "folder_costume")
            archive_path = models / "mutsumi.zst"
            write_archive(archive_path, {"archive_costume/model.json": b"{}"})
            archive_model_path = f"{archive_path.resolve()}::archive_costume/model.json"

            with (
                patch.object(model_manager, "MODELS_DIR", models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", root / "missing-band.json"),
            ):
                manager = ModelManager()

            self.assertEqual(["archive_costume", "folder_costume"], [item["id"] for item in manager.get_costumes("mutsumi")])
            self.assertEqual(dir_model_path, manager.get_model_json_path("mutsumi", "folder_costume"))
            self.assertEqual(archive_model_path, manager.get_model_json_path("mutsumi", "archive_costume"))

    def test_archive_overrides_same_costume_from_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            models.mkdir()

            self._write_dir_model(models, "mutsumi", "default")
            archive_path = models / "mutsumi.zst"
            write_archive(archive_path, {"default/model.json": b"{}"})
            archive_model_path = f"{archive_path.resolve()}::default/model.json"

            with (
                patch.object(model_manager, "MODELS_DIR", models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", root / "missing-band.json"),
            ):
                manager = ModelManager()

            self.assertEqual(["default"], [item["id"] for item in manager.get_costumes("mutsumi")])
            self.assertEqual(archive_model_path, manager.get_model_json_path("mutsumi", "default"))

    def test_user_models_override_bundled_models(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bundled_models = root / "bundled" / "models"
            user_models = root / "user" / "models"
            bundled_models.mkdir(parents=True)
            user_models.mkdir(parents=True)

            self._write_dir_model(bundled_models, "kasumi", "casual")
            user_model_path = self._write_dir_model(user_models, "kasumi", "casual")

            with (
                patch.object(model_manager.sys, "frozen", True, create=True),
                patch.object(model_manager, "BUNDLED_MODELS_DIR", bundled_models),
                patch.object(model_manager, "MODELS_DIR", user_models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", root / "missing-band.json"),
            ):
                manager = ModelManager()

            self.assertEqual(user_model_path, manager.get_model_json_path("kasumi", "casual"))

    def test_fixed_others_and_custom_models_are_separate_groups(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            models.mkdir()

            self._write_dir_model(models, "mana")
            self._write_dir_model(models, "asuka")
            self._write_dir_model(models, "mutsumi")
            self._write_dir_model(models, "mutsumi1")
            band_json = root / "band.json"
            band_json.write_text(
                json.dumps({
                    "bands": [
                        {
                            "id": "ave_mujica",
                            "display": "Ave Mujica",
                            "characters": ["mutsumi"],
                        },
                        {
                            "id": "others",
                            "display": "Other Characters",
                            "characters": ["mana", "asuka"],
                        },
                    ]
                }),
                encoding="utf-8",
            )

            with (
                patch.object(model_manager, "MODELS_DIR", models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", band_json),
            ):
                manager = ModelManager()

            self.assertEqual("others", manager.get_character_band("mana"))
            self.assertEqual("others", manager.get_character_band("asuka"))
            self.assertEqual("ave_mujica", manager.get_character_band("mutsumi"))
            self.assertEqual("custom_models", manager.get_character_band("mutsumi1"))
            self.assertEqual(["mutsumi1"], manager.get_band_characters("custom_models"))

    def test_band_json_character_with_same_name_archive_is_not_custom(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            models.mkdir()

            self._write_dir_model(models, "mutsumi", "folder_costume")
            archive_path = models / "mutsumi.zst"
            write_archive(archive_path, {"default/model.json": b"{}"})
            archive_model_path = f"{archive_path.resolve()}::default/model.json"
            band_json = root / "band.json"
            band_json.write_text(
                json.dumps({
                    "bands": [
                        {
                            "id": "ave_mujica",
                            "display": "Ave Mujica",
                            "characters": ["mutsumi"],
                        },
                    ]
                }),
                encoding="utf-8",
            )

            with (
                patch.object(model_manager, "MODELS_DIR", models),
                patch.object(model_manager, "OUTFIT_JSON", root / "missing-outfit.json"),
                patch.object(model_manager, "BAND_JSON", band_json),
            ):
                manager = ModelManager()

            self.assertEqual("ave_mujica", manager.get_character_band("mutsumi"))
            self.assertEqual([], manager.get_band_characters("custom_models"))


if __name__ == "__main__":
    unittest.main()
