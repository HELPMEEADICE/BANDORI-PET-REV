"""Preserve the public SDK marker while applying the Rust redaction rules."""
from typing import Any

from bandori_core import _pet_plugin as native
from bandori_core._pet_plugin import (
    redact_secrets as redact_secrets, restore_secrets as restore_secrets,
)

SECRET_MARKER_KEY = "__bandoripet_secret_value__"


def is_sensitive_key(key: Any) -> bool:
    return native.is_sensitive_key(str(key or ""))
