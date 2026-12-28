from bandori_core._pet_config import screen as normalize_screen_patch


SCREEN_AWARENESS_MIN_INTERVAL_MINUTES = 5
SCREEN_AWARENESS_MAX_INTERVAL_MINUTES = 120
SCREEN_AWARENESS_MODEL_MODE_MAIN = "main"
SCREEN_AWARENESS_MODEL_MODE_AUX = "aux"


SCREEN_AWARENESS_CONFIG_KEYS = (
    "screen_awareness_enabled",
    "screen_awareness_interval_minutes",
    "screen_awareness_character_mode",
    "screen_awareness_character",
    "screen_awareness_max_screenshot_width",
    "screen_awareness_model_mode",
    "screen_awareness_display_mode",
    "screen_awareness_include_process_name",
    "screen_awareness_include_window_title",
)
SCREEN_RECEIVER_KEYS = ("llm_api_url", "llm_model_id", "llm_aux_api_url", "llm_aux_model_id")


def _normalized(key, value):
    patch = {key: value}
    normalize_screen_patch(patch)
    return patch[key]


def clamp_screen_awareness_interval(value) -> int:
    return _normalized("screen_awareness_interval_minutes", value)


def clamp_screen_awareness_screenshot_width(value) -> int:
    return _normalized("screen_awareness_max_screenshot_width", value)


def normalize_screen_awareness_model_mode(value) -> str:
    return _normalized("screen_awareness_model_mode", value)
