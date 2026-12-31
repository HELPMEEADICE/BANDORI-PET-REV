"""History-limit controls used by the Qt profile editor."""

from __future__ import annotations


HISTORY_MESSAGE_LIMIT_UNLIMITED = 0
HISTORY_MESSAGE_LIMIT_SLIDER_MAX = 101


def normalize_history_message_limit(value, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = int(default)
        except (TypeError, ValueError, OverflowError):
            parsed = 2
    if parsed == HISTORY_MESSAGE_LIMIT_UNLIMITED:
        return HISTORY_MESSAGE_LIMIT_UNLIMITED
    return max(2, min(100, parsed))


def history_message_limit_to_slider(value, default: int) -> int:
    normalized = normalize_history_message_limit(value, default)
    return (
        HISTORY_MESSAGE_LIMIT_SLIDER_MAX
        if normalized == HISTORY_MESSAGE_LIMIT_UNLIMITED
        else normalized
    )


def history_message_limit_from_slider(value) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = 2
    if parsed >= HISTORY_MESSAGE_LIMIT_SLIDER_MAX:
        return HISTORY_MESSAGE_LIMIT_UNLIMITED
    return max(2, min(100, parsed))


def history_message_query_limit(value, default: int) -> int | None:
    normalized = normalize_history_message_limit(value, default)
    return None if normalized == HISTORY_MESSAGE_LIMIT_UNLIMITED else normalized
