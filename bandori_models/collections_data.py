"""Shared collection routing for the optional Re LIVE! model packs."""
import json
from pathlib import Path

REVUE_MODELS = "revue_starlight_models"
CROSSOVER = frozenset("kasumi tae rimi saaya arisa pareo chu2 lock rei masuki".split())
# Keep saved character IDs stable. Maya and Rui also have Bandori packages.
REVUE_PACKS = {
    "rs_101": "karen",
    "rs_102": "hikari",
    "rs_103": "mahiru",
    "rs_104": "claudine",
    "rs_105": "maya",
    "rs_106": "junna",
    "rs_107": "nana",
    "rs_108": "futaba",
    "rs_109": "kaoruko",
    "rs_201": "tamao",
    "rs_202": "ichie",
    "rs_203": "fumi",
    "rs_204": "rui",
    "rs_205": "yuyuko",
    "rs_301": "aruru",
    "rs_302": "misora",
    "rs_303": "lalafin",
    "rs_304": "tsukasa",
    "rs_305": "shizuha",
    "rs_401": "akira",
    "rs_402": "michiru",
    "rs_403": "meifan",
    "rs_404": "shiori",
    "rs_405": "yachiyo",
    "rs_406": "stella",
    "rs_407": "shiro",
    "rs_408": "ryoko",
    "rs_409": "minku",
    "rs_410": "kuina",
    "rs_501": "koharu",
    "rs_502": "suzu",
    "rs_503": "hisame"
}
_REVUE_KEYS = {name: key for key, name in REVUE_PACKS.items()}


def model_package_path(models_dir: Path, character: str) -> Path:
    if character in REVUE_PACKS:
        return models_dir.with_name(REVUE_MODELS) / f"{REVUE_PACKS[character]}.zst"
    return models_dir / f"{character}.zst"


def model_key(root: Path, stem: str) -> str:
    if root.name == REVUE_MODELS:
        return _REVUE_KEYS.get(stem, stem if stem in REVUE_PACKS else "")
    return stem


def is_revue(key: str) -> bool:
    return key in REVUE_PACKS


def revue_theme_enabled(config, character="") -> bool:
    """A mixed desktop keeps its chosen collection regardless of model order."""
    if config is None:
        return is_revue(character)
    value = config.get("revue_theme", None)
    return value if isinstance(value, bool) else is_revue(character or config.get("character", ""))


def collection_icon_path(revue: bool) -> str:
    from bandori_core.process_utils import app_base_dir, app_icon_path

    if revue:
        icon = app_base_dir() / "band_logo" / "revue_starlight.png"
        if icon.is_file():
            return str(icon)
    return app_icon_path()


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
