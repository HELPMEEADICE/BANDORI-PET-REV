import json
import sys
from collections import OrderedDict
from pathlib import Path, PureWindowsPath

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import QMessageBox

from bandori_core.i18n_manager import tr as _tr
from bandori_core.process_utils import app_base_dir, app_data_dir
from bandori_models.collections_data import REVUE_MODELS, REVUE_PACKS, catalog, is_revue, model_key
from bandori_models.native_assets import request as _asset_request
from bandori_models.zst_model_archive import (
    VIRTUAL_SEP,
    is_virtual_path,
    load_virtual_bytes,
    load_virtual_json,
    prefetch_virtual_resources,
    scan_model_archive,
    virtual_resource_revision,
)

BASE_DIR = app_base_dir()
DATA_DIR = app_data_dir()
MODELS_DIR = DATA_DIR / "models"
BUNDLED_MODELS_DIR = BASE_DIR / "models"
OUTFIT_JSON = BASE_DIR / "outfit.json"
BAND_JSON = BASE_DIR / "band.json"
CHARACTERS_DIR = BASE_DIR / "characters"
MODELS_DOWNLOAD_URL = "https://modelscope.cn/datasets/HELPMEEADICE/BanG-Dream-Live2D/resolve/master/models.zip"
MODEL_FORMAT_MOC = "moc"
MODEL_FORMAT_MOC3 = "moc3"
MODEL_FORMAT_VRM = "vrm"
ARCHIVE_SCAN_CACHE_NAME = ".bandori_model_index.json"
ARCHIVE_SCAN_CACHE_VERSION = 1
_MODEL_JSON_CACHE_LIMIT = 32


def models_dir_exists() -> bool:
    """Return whether a usable model source is available.

    A stale download ``.part`` file, an empty character folder, or unrelated
    files must not suppress the missing-model prompt at startup.
    """
    for root in model_search_dirs():
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith((".", "_")):
                continue
            if entry.is_file() and entry.suffix.lower() == ".zst":
                try:
                    if entry.stat().st_size > 0:
                        return True
                except OSError:
                    continue
            elif entry.is_dir() and has_valid_model_directory(entry):
                return True
    return False


def _model_manifest_candidates(costume_dir: Path):
    model_json = costume_dir / "model.json"
    if model_json.is_file():
        yield model_json
    yield from sorted(
        path for path in costume_dir.glob("*.model3.json") if path.is_file()
    )
    yield from sorted(path for path in costume_dir.glob("*") if path.is_file() and path.suffix.lower() == ".vrm")


def _model_resource_exists(model_json: Path, resource) -> bool:
    if not isinstance(resource, str) or not resource.strip():
        return False
    raw = resource.strip()
    if Path(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        return False
    try:
        return (model_json.parent / Path(*raw.replace("\\", "/").split("/"))).is_file()
    except (OSError, ValueError):
        return False


def is_basic_valid_model_manifest(model_json: Path) -> bool:
    """Check the initial Live2D resources or the loose VRM metadata."""
    if model_json.suffix.lower() == ".vrm":
        try:
            _asset_request("vrm", path=str(model_json), metadata="validate")
        except (OSError, RuntimeError, ValueError):
            return False
        return True
    try:
        data = json.loads(model_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False

    refs = data.get("FileReferences")
    if isinstance(refs, dict):
        moc = refs.get("Moc")
        textures = refs.get("Textures")
    else:
        moc = data.get("model")
        textures = data.get("textures")
    if not _model_resource_exists(model_json, moc):
        return False
    return (
        isinstance(textures, list)
        and bool(textures)
        and all(_model_resource_exists(model_json, texture) for texture in textures)
    )


def has_valid_model_directory(character_dir: Path) -> bool:
    """Return whether a character directory contains at least one loadable costume."""
    try:
        costume_dirs = sorted(path for path in character_dir.iterdir() if path.is_dir())
    except OSError:
        return False
    return any(
        is_basic_valid_model_manifest(manifest)
        for costume_dir in costume_dirs
        for manifest in _model_manifest_candidates(costume_dir)
    )


def model_search_dirs() -> list[Path]:
    dirs = []
    candidates = (BUNDLED_MODELS_DIR, MODELS_DIR) if getattr(sys, "frozen", False) else (MODELS_DIR,)
    for path in (*candidates, *(root.with_name(REVUE_MODELS) for root in candidates)):
        if path not in dirs:
            dirs.append(path)
    return dirs


def model_lookup_dirs() -> list[Path]:
    dirs = []
    candidates = (MODELS_DIR, BUNDLED_MODELS_DIR) if getattr(sys, "frozen", False) else (MODELS_DIR,)
    for path in (*candidates, *(root.with_name(REVUE_MODELS) for root in candidates)):
        if path not in dirs:
            dirs.append(path)
    return dirs


def prompt_download_model_resources(parent=None) -> None:
    message_box = QMessageBox(parent)
    message_box.setIcon(QMessageBox.Icon.Warning)
    message_box.setWindowTitle(_tr("ModelResources.missing_title"))
    message_box.setText(_tr("ModelResources.missing_content"))
    message_box.setStandardButtons(QMessageBox.StandardButton.Ok)
    icon_path = BASE_DIR / "logo.ico"
    if icon_path.exists():
        message_box.setWindowIcon(QIcon(str(icon_path)))
    message_box.exec()
    QDesktopServices.openUrl(QUrl(MODELS_DOWNLOAD_URL))


class ModelManager:
    def __init__(self, scan_models: bool = True, *, discover_models: bool = True):
        """Load model metadata, optionally without discovering model files.

        ``discover_models=False`` is for single-model child processes that
        already received an exact model path from the controller and only need
        display names from the small JSON metadata files.
        """
        self._model_paths: dict[tuple[str, str], str] = {}
        self._character_images: dict[str, str] = {}
        self._characters: dict[str, dict] = {}
        self._costume_names: dict[str, dict[str, str]] = {}
        self._bands: list[dict] = []
        self._advanced_roleplay_cache: dict[str, bool] | None = None
        self._model_json_cache: OrderedDict[str, dict] = OrderedDict()
        if discover_models:
            if scan_models:
                self._scan()
            else:
                self._scan_model_keys()
        self._parse_outfit_json()
        self._parse_band_json()

    def rescan(self):
        """Re-read the models directory after models are added/removed.

        Mirrors __init__'s full-scan path so newly imported (or deleted)
        characters are picked up without recreating the manager.
        """
        self._characters = {}
        self._costume_names = {}
        self._bands = []
        self._advanced_roleplay_cache = None
        self._model_json_cache = OrderedDict()
        self._scan()
        self._parse_outfit_json()
        self._parse_band_json()

    def _scan_model_keys(self):
        self._discover(keys_only=True)

    def _scan_advanced_roleplay_support(self) -> dict[str, bool]:
        support = {character: False for character in self.characters}
        for key in self.characters:
            root = BASE_DIR / "revue_starlight_characters" if is_revue(key) else CHARACTERS_DIR
            folder = root / self.get_display_name(key)
            support[key] = any(path.is_file() for path in folder.glob("*.md"))
        return support

    def _scan(self):
        self._discover(keys_only=False)

    def _discover(self, *, keys_only: bool):
        roots = model_search_dirs()
        # Native catalogs index by basename. Keep collections separate until
        # their package names have been translated to stable character IDs.
        catalogs = []
        try:
            for revue in (False, True):
                group = [root for root in roots if (root.name == REVUE_MODELS) == revue]
                if not group:
                    continue
                sources = [{"path": str(root), "override_folders": root == MODELS_DIR and root != BUNDLED_MODELS_DIR}
                           for root in group]
                result = _asset_request("catalog", roots=sources, mode="keys" if keys_only else "full")
                catalogs.append((group[0], result))
        except ValueError as exc:
            # Earlier ABI-v1 libraries implement individual archive reads but lack the catalog operation.
            if "unknown variant" not in str(exc):
                raise
        except (OSError, RuntimeError):
            # Source checkouts may only have loose models and no native library.
            pass
        else:
            self._character_images = {}
            self._model_paths = {}
            for root, result in catalogs:
                for stem, costumes in result["characters"]:
                    character = model_key(root, stem)
                    if not character:
                        continue
                    if stem in result["images"]:
                        self._character_images[character] = result["images"][stem]
                    self._characters.setdefault(character, {})["costumes"] = list(costumes.values())
                    if not keys_only:
                        self._model_paths.update(((character, item["id"]), item["path"]) for item in costumes.values())
            return
        self._scan_compat(roots, keys_only=keys_only)

    def _scan_compat(self, roots: list[Path], *, keys_only: bool):
        """Discover loose models and reuse existing indexes with an older or unavailable library."""
        self._model_paths = {}
        self._character_images = {}
        placeholder = [{"id": "default", "path": ""}]
        for root in roots:
            if not root.is_dir():
                continue
            entries = [entry for entry in sorted(root.iterdir()) if not entry.name.startswith("_")]
            override = root == MODELS_DIR and root != BUNDLED_MODELS_DIR
            for entry in entries:
                character = model_key(root, entry.name)
                if not entry.is_dir() or not character:
                    continue
                if not keys_only:
                    self._scan_model_dir(entry, override=override)
                elif has_valid_model_directory(entry):
                    self._merge_character_costumes(character, placeholder, override=override)
                    image = self._find_dir_character_image(entry)
                    if image:
                        self._character_images[character] = image

            archive_cache = self._load_archive_scan_cache(root)
            for entry in entries:
                if entry.is_file() and entry.suffix.lower() == ".zst":
                    character = model_key(root, entry.stem)
                    if not character:
                        continue
                    result = self._cached_archive_scan_result(entry, archive_cache)
                    if result is None:
                        result = self._read_model_archive(entry)
                    if keys_only:
                        self._merge_character_costumes(character, placeholder, override=True)
                        if result and result.get("image_path"):
                            self._character_images[character] = result["image_path"]
                    elif result is not None:
                        self._apply_archive_scan_result(result, character)

    @staticmethod
    def _load_archive_scan_cache(root: Path) -> dict:
        cache_path = root / ARCHIVE_SCAN_CACHE_NAME
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != ARCHIVE_SCAN_CACHE_VERSION:
            return {}
        entries = data.get("archives", {})
        return entries if isinstance(entries, dict) else {}

    @staticmethod
    def _cached_archive_scan_result(archive_path: Path, cache: dict):
        resolved = str(archive_path.resolve())
        record = cache.get(resolved)
        if not isinstance(record, dict):
            return None
        try:
            stat = archive_path.stat()
        except OSError:
            return None
        if record.get("size") != stat.st_size or record.get("mtime_ns") != stat.st_mtime_ns:
            return None
        result = record.get("result")
        if not isinstance(result, dict) or result.get("character") != archive_path.stem:
            return None

        prefix = f"{resolved}{VIRTUAL_SEP}"
        costumes = result.get("costumes")
        model_paths = result.get("model_paths")
        image_path = result.get("image_path", "")
        if not isinstance(costumes, list) or not isinstance(model_paths, list):
            return None
        if image_path and (not isinstance(image_path, str) or not image_path.startswith(prefix)):
            return None
        normalized_paths = []
        for item in model_paths:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                return None
            character, costume, model_path = item
            if character != archive_path.stem or not isinstance(costume, str):
                return None
            if not isinstance(model_path, str) or not model_path.startswith(prefix):
                return None
            normalized_paths.append((character, costume, model_path))
        return {
            "character": archive_path.stem,
            "costumes": costumes,
            "image_path": image_path,
            "model_paths": normalized_paths,
        }

    def _merge_character_costumes(self, character: str, costumes: list[dict], override: bool = False):
        existing = self._characters.setdefault(character, {})
        by_id = {
            item.get("id", ""): dict(item)
            for item in existing.get("costumes", [])
            if isinstance(item, dict) and item.get("id")
        }
        for costume in costumes:
            costume_id = costume.get("id", "") if isinstance(costume, dict) else ""
            if not costume_id:
                continue
            if override or costume_id not in by_id:
                by_id[costume_id] = dict(costume)
        existing["costumes"] = sorted(by_id.values(), key=lambda item: item["id"])

    def _scan_model_dir(self, entry: Path, *, override: bool = False):
        char_name = model_key(entry.parent, entry.name)
        costumes = []
        for costume_dir in sorted(entry.iterdir()):
            if not costume_dir.is_dir():
                continue
            model_json = self._find_valid_model_manifest(costume_dir)
            if model_json:
                model_path = str(model_json.resolve())
                costumes.append({
                    "id": costume_dir.name,
                    "path": model_path,
                    "format": self._model_format_from_path(model_path),
                })
                self._model_paths[(char_name, costume_dir.name)] = model_path
        image_path = self._find_dir_character_image(entry)
        if image_path:
            self._character_images[char_name] = image_path
        if costumes:
            self._merge_character_costumes(char_name, costumes, override=override)

    def _read_model_archive(self, archive_path: Path):
        try:
            return scan_model_archive(archive_path)
        except Exception as exc:
            print(f"Failed to scan model archive {archive_path}: {exc}")
            return None

    def _apply_archive_scan_result(self, result: dict, character: str = ""):
        character = character or result["character"]
        for _, costume_id, model_path in result["model_paths"]:
            self._model_paths[(character, costume_id)] = model_path
        if result["image_path"]:
            self._character_images[character] = result["image_path"]
        self._merge_character_costumes(character, result["costumes"], override=True)

    def _parse_outfit_json(self):
        chars = catalog(OUTFIT_JSON, "characters")
        for key, info in chars.items():
            self._characters.setdefault(key, {})
            self._characters[key]["display"] = info.get("display", key)
            costumes = info.get("costumes", {})
            if costumes:
                self._costume_names.setdefault(key, {})
                self._costume_names[key].update(costumes)

    def _parse_band_json(self):
        configured_bands = catalog(BAND_JSON, "bands")
        configured_character_keys = set()
        seen = set()
        for band in configured_bands:
            configured_character_keys.update(
                c for c in band.get("characters", [])
                if isinstance(c, str) and c
            )
            characters = [
                c for c in band.get("characters", [])
                if c in self._characters and self.get_costumes(c)
            ]
            if not characters:
                continue
            seen.update(characters)
            self._bands.append({
                "id": band.get("id", ""),
                "display": band.get("display", band.get("id", "")),
                "logo": str((BASE_DIR / band.get("logo", "")).resolve()) if band.get("logo") else "",
                "characters": characters,
            })

        ungrouped = [
            c for c in self.characters
            if c not in configured_character_keys and c not in seen and self.get_costumes(c)
        ]
        if ungrouped:
            self._bands.append({
                "id": "custom_models",
                "display": _tr("ModelManager.custom_models_band"),
                "characters": ungrouped,
            })

    @property
    def characters(self) -> list[str]:
        return list(self._characters.keys())

    @property
    def bands(self) -> list[dict]:
        return self._bands

    def get_band_display_name(self, band_id: str) -> str:
        for band in self._bands:
            if band["id"] == band_id:
                return band["display"]
        return band_id

    def get_band_characters(self, band_id: str) -> list[str]:
        for band in self._bands:
            if band["id"] == band_id:
                return band["characters"]
        return []

    def get_character_band(self, character: str) -> str:
        for band in self._bands:
            if character in band["characters"]:
                return band["id"]
        return ""

    def has_advanced_roleplay(self, character: str) -> bool:
        if self._advanced_roleplay_cache is None:
            self._advanced_roleplay_cache = self._scan_advanced_roleplay_support()
        return self._advanced_roleplay_cache.get(character, False)

    def get_band_advanced_roleplay_status(self, band_id: str) -> str:
        characters = self.get_band_characters(band_id)
        if not characters:
            return "red"

        supported_count = sum(
            1 for character in characters
            if self.has_advanced_roleplay(character)
        )
        if supported_count == len(characters):
            return "green"
        if supported_count > 0:
            return "yellow"
        return "red"

    def get_display_name(self, character: str) -> str:
        return self._characters.get(character, {}).get("display", character.title())

    def get_character_image_path(self, character: str) -> str:
        image_path = self._get_character_image_source(character)
        return "" if is_virtual_path(image_path) else image_path

    def get_character_image_data(self, character: str) -> bytes:
        image_path = self._get_character_image_source(character)
        if not is_virtual_path(image_path):
            return b""
        model_path = self._model_paths.get((character, self.get_default_costume(character)), "")
        if is_virtual_path(model_path):
            try:
                # The picker needs the portrait now and the default costume's
                # metadata next. Rust groups both reads into one archive pass.
                prefetch_virtual_resources([image_path, model_path])
            except (OSError, ValueError, KeyError, RuntimeError):
                # Optional metadata must not prevent a valid portrait loading.
                pass
        for attempt in range(2):
            try:
                # Retry from the archive so a failed/empty cached read cannot
                # leave both the picker and chat avatars blank for this session.
                if attempt == 0:
                    data = load_virtual_bytes(image_path)
                else:
                    data = load_virtual_bytes(image_path, cache=False)
                if not data:
                    raise ValueError("empty character image")
                return data
            except Exception as exc:
                if attempt == 1:
                    print(f"Failed to load archive character image {image_path}: {exc}")
                    return b""
                if isinstance(exc, KeyError):
                    # A replaced package can move its portrait member. Ignore
                    # the persisted catalog and rediscover just this character.
                    image_path = self._refresh_character_image_source(character)
                    if not is_virtual_path(image_path):
                        return b""

    def _get_character_image_source(self, character: str) -> str:
        image_path = self._character_images.get(character, "")
        if not image_path and character not in getattr(self, "_characters", {}):
            return ""
        if image_path and (is_virtual_path(image_path) or Path(image_path).is_file()):
            return image_path
        # Startup discovery may have failed while a package was being written
        # or temporarily unavailable. A missing entry is not a permanent miss.
        return self._refresh_character_image_source(character)

    def _refresh_character_image_source(self, character: str) -> str:
        image_path = ""
        for root in model_search_dirs():
            if is_revue(character) != (root.name == REVUE_MODELS):
                continue
            stem = REVUE_PACKS.get(character, character)
            directory_image = self._find_dir_character_image(root / stem)
            if directory_image:
                image_path = directory_image
            archive = root / f"{stem}.zst"
            if archive.is_file():
                result = self._read_model_archive(archive)
                if result and result.get("image_path"):
                    image_path = result["image_path"]
        if image_path:
            self._character_images[character] = image_path
        else:
            self._character_images.pop(character, None)
        return image_path

    @staticmethod
    def _find_dir_character_image(char_dir: Path) -> str:
        for ext in ("png", "jpg", "webp"):
            path = char_dir / f"character.{ext}"
            if path.is_file():
                return str(path.resolve())
        return ""

    @classmethod
    def _find_model_manifest(cls, costume_dir: Path) -> Path | None:
        return next(_model_manifest_candidates(costume_dir), None)

    @classmethod
    def _find_valid_model_manifest(cls, costume_dir: Path) -> Path | None:
        return next(
            (
                path for path in _model_manifest_candidates(costume_dir)
                if is_basic_valid_model_manifest(path)
            ),
            None,
        )

    @staticmethod
    def _native_metadata(path: str) -> dict | None:
        try:
            return _asset_request("model_metadata", path=str(path))
        except (OSError, ValueError, KeyError, RuntimeError):
            # Older libraries and loose source checkouts use the Python reader.
            return None

    def _model_format_from_path(self, path: str) -> str:
        if str(path).lower().endswith(".vrm"):
            return MODEL_FORMAT_VRM
        if str(path).lower().endswith(".model3.json"):
            return MODEL_FORMAT_MOC3
        metadata = self._native_metadata(path)
        if metadata is not None:
            return metadata["format"]
        try:
            data = self._read_model_json(path)
        except (json.JSONDecodeError, OSError, ValueError, KeyError, RuntimeError, UnicodeDecodeError):
            return MODEL_FORMAT_MOC
        return self._model_format_from_data(data)

    @staticmethod
    def _model_format_from_data(data: dict) -> str:
        if isinstance(data, dict) and (
            isinstance(data.get("FileReferences"), dict)
            or str(data.get("Version", "")).startswith("3")
        ):
            return MODEL_FORMAT_MOC3
        return MODEL_FORMAT_MOC

    def get_costumes(self, character: str) -> list[dict]:
        return self._characters.get(character, {}).get("costumes", [])

    def get_costume_display_name(self, character: str, costume_id: str) -> str:
        return self._costume_names.get(character, {}).get(costume_id, costume_id)

    def get_default_costume(self, character: str) -> str:
        costumes = self.get_costumes(character)
        if not costumes:
            return ""
        preferred = ["live_default", "casual", "school_winter", "school_summer"]
        costume_ids = [c["id"] for c in costumes]
        for pref in preferred:
            if pref in costume_ids:
                return pref
        return costumes[0]["id"]

    def get_model_json_path(self, character: str, costume: str) -> str:
        model_path = self._model_paths.get((character, costume), "")
        if model_path:
            return model_path
        for root in model_lookup_dirs():
            if is_revue(character) != (root.name == REVUE_MODELS):
                continue
            path = self._find_valid_model_manifest(root / REVUE_PACKS.get(character, character) / costume)
            if path:
                return str(path.resolve())
        return ""

    def get_model_format(self, character: str, costume: str) -> str:
        for item in self.get_costumes(character):
            if item.get("id") == costume and item.get("format") in {MODEL_FORMAT_MOC, MODEL_FORMAT_MOC3, MODEL_FORMAT_VRM}:
                return item["format"]
        path = self.get_model_json_path(character, costume)
        if not path:
            return ""
        return self._model_format_from_path(path)

    def _read_model_json(self, path: str) -> dict:
        if is_virtual_path(path):
            revision = virtual_resource_revision(path)
        else:
            stat = Path(path).stat()
            revision = (stat.st_size, stat.st_mtime_ns)
            if str(path).lower().endswith(".vrm"):
                sidecar = Path(path).with_suffix(".pet.json")
                if sidecar.is_file():
                    revision += (sidecar.stat().st_mtime_ns,)
        cached = self._model_json_cache.get(path)
        if cached is not None and cached[0] == revision:
            self._model_json_cache.move_to_end(path)
            return cached[1]
        if is_virtual_path(path):
            data = load_virtual_json(path)
        elif str(path).lower().endswith(".vrm"):
            from bandori_models.vrm_manifest import vrm_capabilities
            data = vrm_capabilities(Path(path))
        else:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        self._model_json_cache[path] = (revision, data)
        while len(self._model_json_cache) > _MODEL_JSON_CACHE_LIMIT:
            self._model_json_cache.popitem(last=False)
        return data

    def get_motion_names(self, character: str, costume: str) -> list[str]:
        path = self.get_model_json_path(character, costume)
        if not path:
            return []
        metadata = self._native_metadata(path)
        if metadata is not None:
            return metadata["motions"]
        try:
            data = self._read_model_json(path)
        except (json.JSONDecodeError, OSError, ValueError, KeyError, RuntimeError, UnicodeDecodeError):
            return []
        motions = data.get("motions", {})
        if not motions and isinstance(data.get("FileReferences"), dict):
            motions = data.get("FileReferences", {}).get("Motions", {})
        if not isinstance(motions, dict):
            return []
        return sorted(str(name) for name in motions if name)

    def get_expression_names(self, character: str, costume: str) -> list[str]:
        path = self.get_model_json_path(character, costume)
        if not path:
            return []
        metadata = self._native_metadata(path)
        if metadata is not None:
            return metadata["expressions"]
        try:
            data = self._read_model_json(path)
        except (json.JSONDecodeError, OSError, ValueError, KeyError, RuntimeError, UnicodeDecodeError):
            return []
        expressions = data.get("expressions", [])
        if not expressions and isinstance(data.get("FileReferences"), dict):
            expressions = data.get("FileReferences", {}).get("Expressions", [])
        if not isinstance(expressions, list):
            return []
        names = [
            str(item.get("name") or item.get("Name"))
            for item in expressions
            if isinstance(item, dict) and (item.get("name") or item.get("Name"))
        ]
        return sorted(names)
