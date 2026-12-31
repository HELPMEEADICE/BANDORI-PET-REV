"""Localized relationship labels and account selection for the Qt settings pages."""

from bandori_core.i18n_manager import tr as _tr
from bandori_core.config_manager import DEFAULT_USER_PROFILE_KEY


DEFAULT_USER_KEY = DEFAULT_USER_PROFILE_KEY
ROLE_USER_KEY_PREFIX = "__role__:"

# Reserved "character" key for cross-character (global) user-profile memories.
# These memories describe the user themselves and apply to every character the
# user talks to, so they are stored under this sentinel character key and merged
# into every character's context.
GLOBAL_MEMORY_CHARACTER = "__global__"

MOOD_LABELS = {
    "calm": "平静",
    "happy": "开心",
    "excited": "兴奋",
    "soft": "柔和",
    "concerned": "担心",
    "sad": "低落",
    "hurt": "受伤",
    "annoyed": "有点生气",
    "angry": "生气",
    "shy": "害羞",
    "thoughtful": "思考中",
    "surprised": "惊讶",
    "tired": "疲惫",
}

MEMORY_KIND_LABELS = {
    "manual": "手动记忆",
    "favorite": "收藏语句",
    "profile": "用户信息",
    "preference": "偏好",
    "relationship": "关系",
    "note": "记录",
}


def user_key_from_config(config_manager) -> str:
    if not config_manager:
        return DEFAULT_USER_KEY
    pov_mode = str(config_manager.get("pov_mode", "off") or "off")
    if pov_mode == "role":
        role_character = str(config_manager.get("pov_role_character", "") or "").strip()
        if role_character:
            return ROLE_USER_KEY_PREFIX + role_character
    active_profile = str(config_manager.get("active_user_profile", "") or "").strip()
    profiles = config_manager.get("user_profiles", [])
    if active_profile and isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            key = str(profile.get("key", "") or "").strip()
            if key == active_profile:
                return key or DEFAULT_USER_KEY
    user_name = str(config_manager.get("user_name", "") or "").strip()
    return user_name or DEFAULT_USER_KEY


def role_character_from_user_key(user_key: str) -> str:
    key = str(user_key or "")
    if key.startswith(ROLE_USER_KEY_PREFIX):
        return key[len(ROLE_USER_KEY_PREFIX):]
    return ""


def display_user_name(user_key: str) -> str:
    if not user_key or user_key == DEFAULT_USER_KEY:
        return ""
    role_character = role_character_from_user_key(user_key)
    if role_character:
        return _tr("Relationship.role_user_display", "皮上角色：{role}", role=role_character)
    return user_key


def mood_label(mood: str) -> str:
    if not mood:
        return _tr("Relationship.mood_calm", "平静")
    key = str(mood).strip()
    return _tr(f"Relationship.mood_{key}", MOOD_LABELS.get(key, key))


def affection_label(value: int) -> str:
    if value >= 85:
        return _tr("Relationship.affection_very_close", "非常亲近")
    if value >= 70:
        return _tr("Relationship.affection_close", "亲近")
    if value >= 55:
        return _tr("Relationship.affection_familiar", "熟悉")
    if value >= 40:
        return _tr("Relationship.affection_normal", "普通")
    if value >= 25:
        return _tr("Relationship.affection_distant", "疏离")
    return _tr("Relationship.affection_tense", "紧张")
