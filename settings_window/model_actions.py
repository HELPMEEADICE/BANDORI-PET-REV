"""Shared action lookups for the character detail worker and behavior page."""

from bandori_live2d.click_motion_presets import BUILTIN_PROFILE_NAMES, resolve_preset_to_actions
from bandori_live2d.live2d_click_actions import normalize_click_motion_actions


def read_action_names(manager, item: dict, *, cancelled=None) -> tuple[list[str], list[str]]:
    character, costume = item["character"], item["costume"]
    read = getattr(manager, "get_action_names", None)
    if callable(read):
        return read(character, costume)
    # Older model providers expose the two lists independently.
    motions = manager.get_motion_names(character, costume)
    if cancelled is not None and cancelled():
        return [], []
    return motions, manager.get_expression_names(character, costume)


def profile_actions(name: str, character: str, motions: list[str], expressions: list[str],
                    profiles: list[dict]) -> dict | None:
    name = str(name or "").strip()
    if not name:
        return None
    if name in BUILTIN_PROFILE_NAMES:
        actions = resolve_preset_to_actions(name, motions, expressions, character)
    else:
        profile = next((p for p in profiles if p.get("name") == name), None)
        if not profile:
            return None
        actions = profile.get("click_motion_actions", {})
    return normalize_click_motion_actions(actions, motions, expressions)
