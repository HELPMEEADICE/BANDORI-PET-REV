from bandori_core import _pet_config

CLICK_MOTION_AUTO = ""
CLICK_MOTION_RANDOM = "__random__"
CLICK_MOTION_NONE = "__none__"
CLICK_MOTION_REGIONS = tuple(_pet_config.CLICK_REGIONS)

CLICK_MOTION_SPECIAL_VALUES = {
    CLICK_MOTION_AUTO,
    CLICK_MOTION_RANDOM,
    CLICK_MOTION_NONE,
}


def normalize_click_motion_actions(actions, valid_motions=None, valid_expressions=None) -> dict[str, dict[str, str]]:
    motions = set(map(str, valid_motions)) if valid_motions is not None else None
    expressions = set(map(str, valid_expressions)) if valid_expressions is not None else None
    profile = _pet_config.actions({"click_motion_actions": actions}, motions, expressions)
    return profile.get("click_motion_actions", {})
