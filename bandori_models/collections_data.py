"""Shared collection routing for the optional Re LIVE! model packs."""
import json
from pathlib import Path

REVUE_MODELS = "revue_starlight_models"
CROSSOVER = frozenset("kasumi tae rimi saaya arisa pareo chu2 lock rei masuki".split())
PACK_URL = "https://raw.githubusercontent.com/HELPMEEADICE/BANDORI-PET-REV/revue_starlight_assets"


def is_revue(key: str) -> bool:
    return bool(key and key.startswith("rs_") and len(key) == 6 and key[3:].isdigit())


def resource_dir(base: Path, key: str, name: str) -> Path:
    return base / (f"revue_starlight_{name}" if is_revue(key) else name)


def catalog(path: Path, field: str):
    """Combine the two metadata files while allowing a base-only installation."""
    result = {} if field == "characters" else []
    for file in (path, path.with_name("revue_starlight_" + path.name)):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = data.get(field) if isinstance(data, dict) else None
        if isinstance(items, type(result)):
            if isinstance(result, dict):
                result.update(items)
            else:
                result.extend(items)
    return result
