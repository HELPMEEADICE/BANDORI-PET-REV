"""Settings-facing access to the native click-motion preset catalogue and matcher."""

from functools import cache

from bandori_live2d.live2d_click_actions import CLICK_MOTION_AUTO, CLICK_MOTION_REGIONS
from bandori_models import native_assets

__all__ = [
    "BUILTIN_CLICK_MOTION_PROFILES", "BUILTIN_PROFILE_NAMES",
    "CLICK_MOTION_AUTO", "CLICK_MOTION_REGIONS", "builtin_click_motion_profiles",
    "normalize_click_motion_profile", "preset_combo_label", "preset_display_name",
    "resolve_expression_by_tag", "resolve_motion_by_tag", "resolve_preset_to_actions",
]

BUILTIN_CLICK_MOTION_PROFILES: list[dict]


@cache
def builtin_click_motion_profiles() -> list[dict]:
    return native_assets.request("presets")


def __getattr__(name):
    # Keep the original list importable without loading pet-assets on config startup.
    if name == "BUILTIN_CLICK_MOTION_PROFILES":
        return builtin_click_motion_profiles()
    raise AttributeError(name)


def resolve_motion_by_tag(tag: str, motion_names: list[str], char_name: str = "") -> str:
    return native_assets.request(
        "resolve_tag", tag=tag, character=char_name or "", motions=motion_names, expressions=[],
    )["motion"]


def resolve_expression_by_tag(tag: str, expression_names: list[str], char_name: str = "") -> str:
    return native_assets.request(
        "resolve_tag", tag=tag, character=char_name or "", motions=[], expressions=expression_names,
    )["expression"]


def resolve_preset_to_actions(
    preset: str | dict,
    motion_names: list[str],
    expression_names: list[str],
    char_name: str = "",
) -> dict[str, dict[str, str]]:
    # Settings resolves built-ins by ID. Plugin callers may supply their own tag map.
    selector = {"name": preset} if isinstance(preset, str) else {"tags": preset.get("tags", {})}
    return native_assets.request(
        "resolve_preset", **selector, character=char_name or "",
        motions=motion_names, expressions=expression_names,
    )


def normalize_click_motion_profile(profile) -> dict | None:
    if not isinstance(profile, dict):
        return None
    name = str(profile.get("name", "")).strip()
    if not name:
        return None
    actions = {}
    raw_actions = profile.get("click_motion_actions", {})
    if isinstance(raw_actions, dict):
        for region in CLICK_MOTION_REGIONS:
            if region in raw_actions and isinstance(raw_actions[region], dict):
                motion = str(raw_actions[region].get("motion", "")).strip()
                expression = str(raw_actions[region].get("expression", "")).strip()
                if motion or expression:
                    actions[region] = {
                        "motion": motion,
                        "expression": expression,
                    }
    return {
        "name": name,
        "click_motion_actions": actions,
    }


_PRESET_DISPLAY_DEFAULTS = {
    "auto": ("自动选择", "系统根据点击区域自动匹配合适的动作"),
    "genki": ("元气开朗", "充满活力的笑脸与积极反应"),
    "tsundere": ("傲娇", "嘴上不饶人但内心害羞的经典傲娇反应"),
    "shy": ("害羞内向", "容易害羞、轻微社恐的可爱反应"),
    "cool": ("冷静理智", "沉着冷静的认真反应"),
    "surprised": ("惊讶意外", "对各种触碰都感到惊讶的反应"),
    "random": ("随机", "每次点击随机播放动作"),
}

# Config files reserve the built-in names even when the renderer is unavailable.
BUILTIN_PROFILE_NAMES = set(_PRESET_DISPLAY_DEFAULTS)


def preset_display_name(preset: dict, tr_func=None) -> str:
    i18n_key = preset.get("i18n_key", "")
    if tr_func and i18n_key:
        return tr_func(i18n_key)
    name = preset["name"]
    return _PRESET_DISPLAY_DEFAULTS.get(name, (name, ""))[0]


def preset_combo_label(preset: dict, tr_func=None) -> str:
    name = preset_display_name(preset, tr_func)
    return f"[{name}]"
