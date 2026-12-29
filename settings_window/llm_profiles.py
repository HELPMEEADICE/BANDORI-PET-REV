"""API profile identity and selection rules independent of Qt widgets."""

from bandori_core import _pet_config
from bandori_platform.screen_awareness_config import SCREEN_RECEIVER_KEYS


# Credentials and the model destinations must be committed together.
LLM_CONNECTION_KEYS = frozenset((*SCREEN_RECEIVER_KEYS, "llm_api_key", "llm_aux_api_key"))
_IDENTITY_KEYS = (
    *LLM_CONNECTION_KEYS, "llm_aux_enable_thinking", "llm_aux_vision_fallback_enabled", "llm_api_mode",
)

LLM_API_PROFILE_KEYS = (
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "llm_aux_api_url",
    "llm_aux_api_key",
    "llm_aux_model_id",
    "llm_aux_enable_thinking",
    "llm_aux_vision_fallback_enabled",
    "llm_live2d_outfit_recognition_enabled",
    "llm_api_mode",
    "llm_web_search_enabled",
    "llm_web_search_engine",
    "llm_web_search_show_sources",
    "llm_web_fetch_enabled",
    "llm_auto_continue_enabled",
    "llm_auto_continue_max_turns",
    "llm_chat_history_message_limit",
    "llm_compact_history_message_limit",
    "llm_cross_chat_history_enabled",
    "llm_enable_thinking",
    "llm_show_reasoning",
)


def normalized_profiles(raw) -> list[dict]:
    # The editor shares pet-config's rules, without merging deleted built-ins
    # back into the list while the user is editing.
    if not isinstance(raw, list):
        return []
    by_name = {}
    for entry in raw:
        if isinstance(entry, dict) and (profile := _pet_config.llm(entry)):
            by_name.setdefault(profile["name"], profile)
    return list(by_name.values())


def saved_profile(config, name: str) -> dict:
    if not config:
        return {"name": name}
    missing = object()
    data = {key: value for key in LLM_API_PROFILE_KEYS if (value := config.get(key, missing)) is not missing}
    return _pet_config.llm({**data, "name": name}) or {"name": name}


def _equal(left: dict, right: dict, keys) -> bool:
    return all(left.get(key) == right.get(key) for key in keys)


def matching_profile(current: dict, profiles: list[dict], selected: str, active: str) -> str:
    """Prefer a perfect match, then selected, active and first matching connection."""
    first = ""
    preferred = ""
    for profile in profiles:
        if not _equal(current, profile, _IDENTITY_KEYS):
            continue
        name = profile["name"]
        if _equal(current, profile, LLM_API_PROFILE_KEYS):
            return name
        if name == selected or (not preferred and name == active):
            preferred = name
        if not first:
            first = name
    return preferred or first


def displayed_profile(current: dict, profiles: list[dict], active: str) -> tuple[str, bool]:
    """Display a modified active profile even when its destination is being edited."""
    has_main = bool(current.get("llm_api_url") or current.get("llm_api_key") or current.get("llm_model_id"))
    active_name = next((profile["name"] for profile in profiles if profile["name"] == active), "")
    if not has_main:
        return active_name, bool(active_name)
    for profile in profiles:
        if _equal(current, profile, LLM_API_PROFILE_KEYS):
            return profile["name"], False
    if active_name:
        return active_name, True
    for profile in profiles:
        if _equal(current, profile, _IDENTITY_KEYS):
            return profile["name"], True
    return "", True
