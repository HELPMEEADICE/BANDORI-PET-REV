"""Import and manage user-supplied Live2D and VRM models."""

import shutil
from pathlib import Path, PureWindowsPath

from bandori_models.model_manager import MODELS_DIR
from bandori_models.native_assets import request as _asset_request

CUSTOM_MARKER_FILENAME = "_custom.json"
MODEL_JSON_NAME = "model.json"
MODEL3_JSON_SUFFIX = ".model3.json"
_INVALID_NAME_CHARS = '<>:"/\\|?*'
_MAX_NAME_LENGTH = 64


class CustomModelImportError(Exception):
    """Raised when a custom model cannot be imported.

    The message is user-facing (already localized by the caller via a
    structured ``code``), so keep ``code`` machine-readable and pass any
    format args through ``params``.
    """

    def __init__(self, code: str, **params):
        super().__init__(code)
        self.code = code
        self.params = params


def _is_safe_folder_name_char(character: str) -> bool:
    return (
        character not in _INVALID_NAME_CHARS
        and ord(character) >= 32
        and ord(character) != 127
    )


def sanitize_character_name(name: str) -> str:
    """Turn a user-entered display name into a safe folder name.

    The folder name doubles as the display name (matching how built-ins
    work), so we only strip what the filesystem or the scanner can't handle.
    ModelManager skips entries starting with ``_``, so those are stripped too.
    """
    cleaned = "".join(ch for ch in str(name or "") if _is_safe_folder_name_char(ch))
    cleaned = cleaned.strip().strip(".")
    while cleaned.startswith("_"):
        cleaned = cleaned[1:].lstrip()
    cleaned = cleaned[:_MAX_NAME_LENGTH].strip()
    return cleaned


def sanitize_costume_id(costume_id: str, fallback: str = "default") -> str:
    cleaned = "".join(ch for ch in str(costume_id or "") if _is_safe_folder_name_char(ch))
    cleaned = cleaned.strip().strip(".")
    while cleaned.startswith("_"):
        cleaned = cleaned[1:].lstrip()
    cleaned = cleaned[:_MAX_NAME_LENGTH].strip()
    return cleaned or fallback


def _custom_character_dir(character: str) -> Path | None:
    raw = str(character or "")
    if not raw or Path(raw).name != raw or PureWindowsPath(raw).name != raw:
        return None
    try:
        models_root = MODELS_DIR.resolve()
        target = (MODELS_DIR / raw).resolve()
    except (OSError, RuntimeError):
        return None
    return target if target.parent == models_root else None


def is_custom_character(character: str) -> bool:
    target = _custom_character_dir(character)
    return bool(target and (target / CUSTOM_MARKER_FILENAME).is_file())


def delete_custom_character(character: str) -> None:
    """Delete an imported custom character. Refuses to touch built-ins."""
    target = _custom_character_dir(character)
    if target is None or not (target / CUSTOM_MARKER_FILENAME).is_file():
        raise CustomModelImportError("not_custom")
    shutil.rmtree(target)


def _import_model(source_kind: str, source: str, display_name: str, costume_id: str) -> tuple[str, list[str]]:
    try:
        result = _asset_request(
            "import_model",
            source_kind=source_kind,
            source=str(Path(source)),
            models_dir=str(MODELS_DIR),
            character=sanitize_character_name(display_name),
            costume_id=sanitize_costume_id(costume_id, fallback=""),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise CustomModelImportError("copy_failed", detail=str(exc)) from exc
    if "Err" in result:
        error = result["Err"]
        raise CustomModelImportError(error["code"], **error.get("params", {}))
    imported = result["Ok"]
    return imported["character"], imported["costumes"]


def import_from_folder(folder: str, display_name: str,
                       costume_id: str = "default") -> tuple[str, list[str]]:
    """Import a custom model from a folder. Returns (character, [costume_ids])."""
    return _import_model("folder", folder, display_name, costume_id)


def import_from_vrm(vrm_path: str, display_name: str,
                    costume_id: str = "default") -> tuple[str, list[str]]:
    """Import one embedded VRM and its optional motion manifest/resources."""
    return _import_model("vrm", vrm_path, display_name, costume_id)


def import_from_zip(zip_path: str, display_name: str,
                    costume_id: str = "default") -> tuple[str, list[str]]:
    """Import a custom model from a ZIP archive. Returns (character, [costume_ids])."""
    return _import_model("zip", zip_path, display_name, costume_id)
