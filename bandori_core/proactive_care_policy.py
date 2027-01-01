from __future__ import annotations

from bandori_core import _pet_scheduler as _native
from bandori_core.reminder_core import normalize_time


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


def normalize_proactive_care_policy(value) -> dict:
    raw = value if isinstance(value, dict) else {}
    return _native.normalize_care(raw, normalize_time(raw.get("quiet_start")), normalize_time(raw.get("quiet_end")))


def editable_care_policy(value):
    return {k: v for k, v in normalize_proactive_care_policy(value).items() if k not in RUNTIME_FIELDS}
