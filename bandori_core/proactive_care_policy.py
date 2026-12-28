from __future__ import annotations

from datetime import datetime, timedelta

from bandori_core import _pet_scheduler as _native
from bandori_core.reminder_core import isoformat, normalize_time, parse_iso_datetime


PROACTIVE_CARE_POLICY_CONFIG_KEY = "proactive_care_policy"
RUNTIME_FIELDS = ("last_care_at", "last_screen_awareness_at", "last_skip_reason")

CARE_RULE_MODES = {"normal", "quiet", "silent", "encourage"}
CARE_DESKTOP_STATES = (
    "gaming",
    "media",
    "coding",
    "writing",
    "chatting",
    "web",
    "desktop",
    "idle",
    "unknown",
)


def default_proactive_care_policy() -> dict:
    return _native.normalize_care({}, "", "")


def normalize_proactive_care_policy(value) -> dict:
    raw = value if isinstance(value, dict) else {}
    return _native.normalize_care(raw, normalize_time(raw.get("quiet_start")), normalize_time(raw.get("quiet_end")))


def editable_care_policy(value):
    return {k: v for k, v in normalize_proactive_care_policy(value).items() if k not in RUNTIME_FIELDS}


def _parameters(policy, state):
    rule = policy["state_rules"][state]
    quiet = None
    if policy["quiet_hours_enabled"]:
        quiet = (_minutes_of_day(policy["quiet_start"]), _minutes_of_day(policy["quiet_end"]))
    return (
        policy["enabled"], policy["global_cooldown_minutes"], quiet, rule["mode"],
        rule["cooldown_multiplier"], rule["allow_screen_awareness"], rule["allow_lifestyle_reminders"],
    )


def screen_eligible_at(policy, now, state, anchor):
    policy = normalize_proactive_care_policy(policy)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    unit = timedelta(microseconds=1)
    last = parse_iso_datetime(policy["last_care_at"]) if policy["enabled"] else None
    offset = _native.screen_ready(
        _parameters(policy, _state_from_desktop(state)), now.hour * 60 + now.minute,
        (anchor - midnight) // unit, (last - midnight) // unit if last else None,
    )
    return midnight + offset * unit


def _minutes_of_day(time_text: str) -> int:
    normalized = normalize_time(time_text)
    if not normalized:
        return 0
    hour, minute = [int(part) for part in normalized.split(":", 1)]
    return hour * 60 + minute


def _state_from_desktop(desktop_state: dict | None) -> str:
    if not isinstance(desktop_state, dict):
        return "unknown"
    state = str(desktop_state.get("state", "") or "").strip().lower()
    return state if state in CARE_DESKTOP_STATES else "unknown"


def _result(allow: bool, reason: str = "", delay: int | None = None, tone_hint: str = "") -> dict:
    return {
        "allow": bool(allow),
        "reason": reason,
        "next_delay_minutes": delay,
        "tone_hint": tone_hint,
    }


_TONES = {
    "quiet": "用户可能正在专注，语气要轻，不要要求立即回应。",
    "silent": "只在重要健康或睡前提醒时开口，语气要短。",
    "encourage": "用户可能空闲或离开过，语气可以更温和主动。",
    "normal": "自然、简短，像日常关心。",
    "disabled": "自然、简短，不要解释触发机制。",
    "quiet_hours": "勿扰时段内保持安静。",
}


def evaluate_proactive_care(
    policy,
    *,
    kind: str,
    proactive_kind: str = "",
    desktop_state: dict | None = None,
    now: datetime | None = None,
    bypass: bool = False,
) -> dict:
    now = now or datetime.now().replace(microsecond=0)
    policy = normalize_proactive_care_policy(policy)
    kind = str(kind or "").strip()
    proactive_kind = str(proactive_kind or "").strip()
    state = _state_from_desktop(desktop_state)
    last = parse_iso_datetime(policy["last_care_at"]) if policy["enabled"] else None
    reason, delay, tone = _native.evaluate_care(
        _parameters(policy, state), now.hour * 60 + now.minute, state, kind, proactive_kind,
        bool(bypass), (now - last).total_seconds() / 60.0 if last else None,
    )
    return _result(not reason, reason, delay, _TONES.get(tone, ""))


def mark_proactive_care_result(policy, *, kind: str, now: datetime | None = None, skip_reason: str = "") -> dict:
    now = now or datetime.now().replace(microsecond=0)
    policy = normalize_proactive_care_policy(policy)
    policy["last_care_at"], policy["last_screen_awareness_at"], policy["last_skip_reason"] = _native.mark_care(
        policy["last_care_at"], policy["last_screen_awareness_at"], isoformat(now), str(kind or ""), str(skip_reason or ""),
    )
    return policy
