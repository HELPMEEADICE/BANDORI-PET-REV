"""Editable settings URLs. All request construction and I/O live in Rust."""
from urllib.parse import urlsplit

from bandori_core import _pet_llm


def models_api_url(api_url: str) -> str:
    if not api_url:
        return ""
    try:
        return _pet_llm.api_url(api_url, "models")
    except ValueError:
        # Editable settings may still be incomplete. Reject on dispatch.
        return api_url


def supports_openai_responses_api(api_url: str) -> bool:
    try:
        return urlsplit(api_url or "").hostname == "api.openai.com"
    except ValueError:
        return False
