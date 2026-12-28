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
    normalized = _pet_config.actions({"click_motion_actions": actions}).get("click_motion_actions", {})
    if valid_motions is None and valid_expressions is None:
        return normalized
    motions = CLICK_MOTION_SPECIAL_VALUES.union(map(str, valid_motions)) if valid_motions is not None else None
    expressions = set(map(str, valid_expressions)) if valid_expressions is not None else None
    for item in normalized.values():
        if motions is not None and item["motion"] not in motions:
            item["motion"] = ""
        if expressions is not None and item["expression"] not in expressions:
            item["expression"] = ""
    return {key: item for key, item in normalized.items() if item["motion"] or item["expression"]}
