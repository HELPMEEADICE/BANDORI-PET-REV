"""Drive the same Rust estimators and localized summary as Chat and Compact."""
import math

from tests.native_llm import agent


def estimate_text_tokens(value):
    return agent("text", value)


def estimate_value_tokens(value):
    return agent("value", value)


def estimate_messages_tokens(messages):
    return agent("messages", messages)


def estimate_untracked_history_usage(messages, *, input_overhead, history_limit):
    return agent("untracked", messages, input_overhead, history_limit)


def _provider_value(value):
    # Non-finite numbers and Python object instances cannot be represented
    # on a JSON wire. Exercise their missing-field equivalents in the probe.
    if isinstance(value, dict):
        return {key: _provider_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_provider_value(item) for item in value]
    if isinstance(value, (str, bool, int)) or isinstance(value, float) and math.isfinite(value):
        return value
    return None


def normalize_token_usage(stats):
    return agent("usage", _provider_value(stats))


def merge_token_usage(total, addition):
    return agent("merge", total, addition)


def token_summary(stats, language="zh_CN"):
    return agent("summary", language, _provider_value(stats))
