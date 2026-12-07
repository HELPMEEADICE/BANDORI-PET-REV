import json
import os
import stat
import struct
import tempfile
import unittest
import warnings
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import bandori_models.custom_model_import as custom_model_import
from bandori_models.custom_model_import import CustomModelImportError, import_from_folder


def _write_model(root: Path, model_path: str = "model.moc", texture_path: str = "textures/texture.png") -> None:
    (root / Path(model_path).parent).mkdir(parents=True, exist_ok=True)
    (root / model_path).write_bytes(b"moc")
    (root / Path(texture_path).parent).mkdir(parents=True, exist_ok=True)
    (root / texture_path).write_bytes(b"png")
    (root / "model.json").write_text(
        json.dumps({
            "model": model_path,
            "textures": [texture_path],
        }),
        encoding="utf-8",
    )


def _write_model3(root: Path) -> None:
    (root / "textures").mkdir(parents=True, exist_ok=True)
    (root / "textures" / "texture_00.png").write_bytes(b"png")
    (root / "motions").mkdir(parents=True, exist_ok=True)
    (root / "motions" / "mtn_smile01_C.motion3.json").write_text(
        '{"Version":3,"Meta":{"Duration":1,"Fps":30,"Loop":false,"AreBeziersRestricted":true,"CurveCount":0,"TotalSegmentCount":0,"TotalPointCount":0,"UserDataCount":0,"TotalUserDataSize":0},"Curves":[]}',
        encoding="utf-8",
    )
    (root / "expressions").mkdir(parents=True, exist_ok=True)
    (root / "expressions" / "exp_smile01.exp3.json").write_text(
        '{"Type":"Live2D Expression","Parameters":[]}',
        encoding="utf-8",
    )
    (root / "model.moc3").write_bytes(b"moc3")
    (root / "model.model3.json").write_text(
        json.dumps({
            "Version": 3,
            "FileReferences": {
                "Moc": "model.moc3",
                "Textures": ["textures/texture_00.png"],
                "Motions": {"mtn_smile01_C": [{"File": "motions/mtn_smile01_C.motion3.json"}]},
                "Expressions": [{"Name": "exp_smile01", "File": "expressions/exp_smile01.exp3.json"}],
            },
        }),
        encoding="utf-8",
    )


class CustomModelImportTest(unittest.TestCase):
    def test_zip_import_rejects_invalid_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "invalid.zip"
            archive.write_bytes(b"not an archive")
            self.assertEqual({}, self._assert_bad_zip(archive, root / "models"))

    def test_zip_import_wraps_encrypted_or_unsupported_member(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "model.zip"
            for field, value in (("flags", 1), ("method", 0xFFFF)):
                with self.subTest(field=field):
                    with zipfile.ZipFile(archive, "w") as handle:
                        handle.writestr("ordinary.txt", "copied first")
                        handle.writestr("unreadable.txt", "contents")
                    local_offsets = {"flags": 6, "method": 8}
                    central_offsets = {"flags": 8, "method": 10}
                    data = bytearray(archive.read_bytes())
                    local = data.rindex(b"PK\x03\x04")
                    central = data.rindex(b"PK\x01\x02")
                    struct.pack_into("<H", data, local + local_offsets[field], value)
                    struct.pack_into("<H", data, central + central_offsets[field], value)
                    archive.write_bytes(data)
                    self._assert_bad_zip(archive, root / "models")

    def test_zip_import_accepts_legacy_compression_methods(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            models = root / "models"
            archive_path = root / "model.zip"
            source.mkdir()
            _write_model(source)
            methods = [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA]
            if hasattr(zipfile, "ZIP_ZSTANDARD"):
                methods.append(zipfile.ZIP_ZSTANDARD)
            for method in methods:
                with self.subTest(method=method):
                    with zipfile.ZipFile(archive_path, "w", compression=method) as archive:
                        for item in source.rglob("*"):
                            if item.is_file():
                                archive.write(item, item.relative_to(source))

                    with patch.object(custom_model_import, "MODELS_DIR", models):
                        character, costumes = custom_model_import.import_from_zip(
                            str(archive_path), f"Zip Character {method}", "default",
                        )

                    self.assertEqual(f"Zip Character {method}", character)
                    self.assertEqual(["default"], costumes)
                    self.assertEqual(b"moc", (models / character / "default" / "model.moc").read_bytes())

    def _assert_bad_zip(self, archive: Path, models: Path, detail: str | None = None):
        with tempfile.TemporaryDirectory(dir=archive.parent) as scratch:
            with (
                patch.dict(os.environ, dict.fromkeys(("TMPDIR", "TMP", "TEMP"), scratch)),
                patch.object(custom_model_import, "MODELS_DIR", models),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                custom_model_import.import_from_zip(str(archive), "Zip Character")
            self.assertEqual([], list(Path(scratch).iterdir()))
        self.assertEqual("bad_zip", raised.exception.code)
        if detail is not None:
            self.assertEqual(detail, raised.exception.params["detail"])
        self.assertFalse(models.exists())
        return raised.exception.params

    def test_zip_extract_rejects_excessive_uncompressed_size(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "large.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("first.bin", b"")
                handle.writestr("second.bin", b"")
            data = bytearray(archive.read_bytes())
            # Declare just over 2 GiB in total without allocating the payload.
            first = data.index(b"PK\x01\x02")
            second = data.index(b"PK\x01\x02", first + 4)
            struct.pack_into("<I", data, first + 24, 1 << 30)
            struct.pack_into("<I", data, second + 24, (1 << 30) + 1)
            archive.write_bytes(data)
            self._assert_bad_zip(archive, root / "models", "archive is too large when extracted")

    def test_zip_extract_counts_duplicate_members_toward_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "many.zip"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                with zipfile.ZipFile(archive, "w") as handle:
                    for _ in range(10_001):
                        handle.writestr("empty.bin", b"")
            self._assert_bad_zip(archive, root / "models", "too many files in archive")

    def test_zip_import_rejects_lzma_crc_mismatch_after_copying_an_entry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "corrupt.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_LZMA) as handle:
                handle.writestr("first.bin", b"valid")
                handle.writestr("last.bin", b"corrupt checksum")
            data = bytearray(archive.read_bytes())
            central = data.rindex(b"PK\x01\x02")
            checksum = struct.unpack_from("<I", data, central + 16)[0]
            struct.pack_into("<I", data, central + 16, checksum ^ 1)
            archive.write_bytes(data)
            self._assert_bad_zip(archive, root / "models", "ZIP LZMA entry has an invalid size or CRC")

    def test_zip_import_rejects_escaping_or_absolute_member_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "unsafe.zip"
            outside = root / "outside.txt"
            outside.write_bytes(b"original")
            for member in ("../outside.txt", "..\\outside.txt", "C:/outside.txt", "//server/share/x"):
                with self.subTest(member=member):
                    with zipfile.ZipFile(archive, "w") as handle:
                        handle.writestr(member, "outside data")
                    self._assert_bad_zip(archive, root / "models", "unsafe path in archive")
                    self.assertEqual(b"original", outside.read_bytes())

    def test_import_rejects_display_name_containing_only_control_characters(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            _write_model(source)

            with (
                patch.object(custom_model_import, "MODELS_DIR", root / "models"),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                import_from_folder(str(source), "\0\n\t", "default")

            self.assertEqual("invalid_name", raised.exception.code)

    def test_import_strips_control_characters_from_costume_id(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            models = root / "models"
            source.mkdir()
            _write_model(source)

            with patch.object(custom_model_import, "MODELS_DIR", models):
                _character, costumes = import_from_folder(
                    str(source),
                    "Test Character",
                    "live\0_01",
                )

            self.assertEqual(["live_01"], costumes)
            self.assertTrue((models / "Test Character" / "live_01" / "model.json").is_file())

    def test_delete_removes_marked_character_inside_models_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models = Path(temp_dir) / "models"
            character = models / "Custom Character"
            character.mkdir(parents=True)
            (character / custom_model_import.CUSTOM_MARKER_FILENAME).write_text(
                "{}",
                encoding="utf-8",
            )

            with patch.object(custom_model_import, "MODELS_DIR", models):
                custom_model_import.delete_custom_character("Custom Character")

            self.assertFalse(character.exists())

    def test_delete_rejects_character_outside_models_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            outside = root / "outside"
            models.mkdir()
            outside.mkdir()
            (outside / custom_model_import.CUSTOM_MARKER_FILENAME).write_text(
                "{}",
                encoding="utf-8",
            )

            with (
                patch.object(custom_model_import, "MODELS_DIR", models),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                custom_model_import.delete_custom_character("../outside")

            self.assertEqual("not_custom", raised.exception.code)
            self.assertTrue(outside.is_dir())

    def test_import_accepts_normal_relative_resources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            models = root / "models"
            source.mkdir()
            _write_model(source)

            with patch.object(custom_model_import, "MODELS_DIR", models):
                character, costumes = import_from_folder(str(source), "Test Character", "default")

            self.assertEqual("Test Character", character)
            self.assertEqual(["default"], costumes)
            self.assertTrue((models / "Test Character" / "default" / "model.json").is_file())
            self.assertTrue((models / "Test Character" / custom_model_import.CUSTOM_MARKER_FILENAME).is_file())

    def test_import_rejects_resource_paths_outside_model_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (root / "outside.png").write_bytes(b"png")
            _write_model(source, texture_path="../outside.png")

            with (
                patch.object(custom_model_import, "MODELS_DIR", root / "models"),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                import_from_folder(str(source), "Unsafe Character", "default")

            self.assertEqual("unsafe_resource_path", raised.exception.code)

    def test_import_rejects_absolute_resource_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "model.moc").write_bytes(b"moc")
            (source / "model.json").write_text(
                json.dumps({
                    "model": "model.moc",
                    "textures": ["C:/outside/texture.png"],
                }),
                encoding="utf-8",
            )

            with (
                patch.object(custom_model_import, "MODELS_DIR", root / "models"),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                import_from_folder(str(source), "Absolute Character", "default")

            self.assertEqual("unsafe_resource_path", raised.exception.code)

    def test_import_accepts_cubism3_model3_resources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            models = root / "models"
            source.mkdir()
            _write_model3(source)

            with patch.object(custom_model_import, "MODELS_DIR", models):
                character, costumes = import_from_folder(str(source), "Moc3 Character", "live_01")

            self.assertEqual("Moc3 Character", character)
            self.assertEqual(["live_01"], costumes)
            self.assertTrue((models / "Moc3 Character" / "live_01" / "model.model3.json").is_file())

    def test_folder_import_preserves_sorted_and_deduplicated_costume_ids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            models = root / "models"
            _write_model(source / "a" / "live")
            _write_model3(source / "b" / "live")
            with patch.object(custom_model_import, "MODELS_DIR", models):
                character, costumes = import_from_folder(source, "Multi", "ignored")

            self.assertEqual(("Multi", ["live", "live_2"]), (character, costumes))
            installed = models / character
            self.assertEqual(b"moc", (installed / "live" / "model.moc").read_bytes())
            self.assertTrue((installed / "live_2" / "model.model3.json").is_file())
            marker = json.loads((installed / custom_model_import.CUSTOM_MARKER_FILENAME).read_text())
            self.assertIs(marker["custom"], True)
            self.assertEqual("source", marker["source"])

    def test_import_rejects_resource_link_outside_costume(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            _write_model(source)
            texture = source / "textures" / "texture.png"
            external = root / "external"
            external.mkdir()
            outside = external / "texture.png"
            outside.write_bytes(b"external")
            texture.unlink()
            if os.name == "nt":
                from _winapi import CreateJunction

                texture.parent.rmdir()
                CreateJunction(str(external), str(texture.parent))
            else:
                texture.symlink_to(outside)

            with (
                patch.object(custom_model_import, "MODELS_DIR", root / "models"),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                import_from_folder(source, "Linked")
            self.assertEqual("unsafe_resource_path", raised.exception.code)
            self.assertEqual("textures/texture.png", raised.exception.params["resource"])
            self.assertEqual(b"external", outside.read_bytes())
            self.assertFalse((root / "models").exists())

    def test_copy_failure_cleans_up_staging_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            first = source / "first"
            last = source / "last"
            _write_model(first)
            _write_model3(last)
            read_only = first / "model.moc"
            read_only.chmod(stat.S_IREAD)
            nested_models = last / "models"

            with (
                patch.object(custom_model_import, "MODELS_DIR", nested_models),
                self.assertRaises(CustomModelImportError) as raised,
            ):
                import_from_folder(source, "New Character")
            self.assertEqual("copy_failed", raised.exception.code)
            self.assertEqual([], list(nested_models.iterdir()))
            self.assertEqual(b"moc", read_only.read_bytes())
            nested_models.rmdir()

            models = root / "models"
            with patch.object(custom_model_import, "MODELS_DIR", models):
                self.assertEqual(("New Character", ["first", "last"]), import_from_folder(source, "New Character"))
            self.assertEqual(["New Character"], [path.name for path in models.iterdir()])

    def test_concurrent_imports_do_not_overwrite_a_character(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            models = root / "models"
            for label in ("one", "two"):
                _write_model(root / label)
                (root / label / "model.moc").write_text(label)

            def import_source(label):
                try:
                    return import_from_folder(root / label, "Shared")
                except CustomModelImportError as error:
                    return error.code

            with (
                patch.object(custom_model_import, "MODELS_DIR", models),
                ThreadPoolExecutor(max_workers=2) as executor,
            ):
                results = list(executor.map(import_source, ("one", "two")))

            self.assertCountEqual([("Shared", ["default"]), "name_exists"], results)
            installed = models / "Shared"
            marker = json.loads((installed / custom_model_import.CUSTOM_MARKER_FILENAME).read_text())
            self.assertEqual(marker["source"], (installed / "default" / "model.moc").read_text())
            self.assertEqual(["Shared"], [path.name for path in models.iterdir()])

if __name__ == "__main__":
    unittest.main()
