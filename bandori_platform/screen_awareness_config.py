from bandori_core.reminder_core import normalize_display_mode


SCREEN_AWARENESS_MIN_INTERVAL_MINUTES = 5
SCREEN_AWARENESS_MAX_INTERVAL_MINUTES = 120
SCREEN_AWARENESS_MODEL_MODE_MAIN = "main"
SCREEN_AWARENESS_MODEL_MODE_AUX = "aux"


def clamp_screen_awareness_interval(value) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError, OverflowError):
        minutes = 30
    return max(
        SCREEN_AWARENESS_MIN_INTERVAL_MINUTES,
        min(SCREEN_AWARENESS_MAX_INTERVAL_MINUTES, minutes),
    )


def clamp_screen_awareness_screenshot_width(value) -> int:
    try:
        width = int(value)
    except (TypeError, ValueError, OverflowError):
        width = 1920
    return max(640, min(1920, width))


def normalize_screen_awareness_model_mode(value) -> str:
    mode = str(value or SCREEN_AWARENESS_MODEL_MODE_MAIN).strip().lower()
    if mode == SCREEN_AWARENESS_MODEL_MODE_AUX:
        return SCREEN_AWARENESS_MODEL_MODE_AUX
    return SCREEN_AWARENESS_MODEL_MODE_MAIN


def _character_mode(value):
    mode = str(value or "").strip()
    return mode if mode in {"random_visible", "default", "fixed"} else "random_visible"


_SCREEN_FIELDS = {
    "screen_awareness_enabled": lambda value: value is True,
    "screen_awareness_interval_minutes": clamp_screen_awareness_interval,
    "screen_awareness_character_mode": _character_mode,
    "screen_awareness_character": lambda value: str(value or "").strip(),
    "screen_awareness_max_screenshot_width": clamp_screen_awareness_screenshot_width,
    "screen_awareness_model_mode": normalize_screen_awareness_model_mode,
    "screen_awareness_display_mode": normalize_display_mode,
    "screen_awareness_include_process_name": bool,
    "screen_awareness_include_window_title": bool,
}
SCREEN_AWARENESS_CONFIG_KEYS = tuple(_SCREEN_FIELDS)
SCREEN_RECEIVER_KEYS = ("llm_api_url", "llm_model_id", "llm_aux_api_url", "llm_aux_model_id")


def normalize_screen_patch(patch):
    """Apply the same rules when loading, accepting and adopting submitted settings."""
    for key, normalize in _SCREEN_FIELDS.items():
        if key in patch:
            patch[key] = normalize(patch[key])
