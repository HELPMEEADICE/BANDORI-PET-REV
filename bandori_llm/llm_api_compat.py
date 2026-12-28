from urllib.parse import urlsplit

from bandori_core import _pet_llm


GOOGLE_GENERATIVE_LANGUAGE_HOST = "generativelanguage.googleapis.com"
GOOGLE_OPENAI_BASE_PATH = "/v1beta/openai"
OPENAI_COMPAT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def openai_compat_headers(
    api_key: str = "",
    *,
    include_content_type: bool = True,
) -> dict[str, str]:
    headers = {"User-Agent": OPENAI_COMPAT_USER_AGENT}
    if include_content_type:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def is_google_generative_language_url(api_url: str) -> bool:
    try:
        return urlsplit(api_url or "").netloc.lower() == GOOGLE_GENERATIVE_LANGUAGE_HOST
    except Exception:
        return False


def append_google_chat_continuation(
    messages: list[dict],
    api_url: str,
    continuation_text: str,
) -> list[dict]:
    """Ensure Gemini chat requests do not end with a prefilled model turn."""
    if not is_google_generative_language_url(api_url) or not messages:
        return messages
    last_message = messages[-1]
    if last_message.get("role") != "assistant" or not str(last_message.get("content", "") or "").strip():
        return messages
    return [
        *messages,
        {
            "role": "user",
            "content": str(continuation_text or "").strip() or "请自然承接上面的对话继续回复。",
        },
    ]


def _endpoint(api_url, mode):
    if not api_url:
        return ""
    try:
        return _pet_llm.api_url(api_url, mode)
    except ValueError:
        # Editable settings may still be incomplete. Reject on dispatch.
        return api_url


def chat_completions_api_url(api_url: str) -> str:
    return _endpoint(api_url, "chat/completions")


def responses_api_url(api_url: str) -> str:
    return _endpoint(api_url, "responses")


def models_api_url(api_url: str) -> str:
    return _endpoint(api_url, "models")


def sanitize_chat_body_for_url(body: dict, api_url: str) -> dict:
    model_id = str(body.get("model", "") or "").lower()
    is_deepseek = "deepseek" in model_id
    if is_deepseek:
        # DeepSeek's OpenAI-compatible API uses ``thinking`` and
        # ``reasoning_effort``.  ``enable_thinking`` is a Qwen-style extension
        # and strict proxies reject the entire request when it is present.
        body.pop("enable_thinking", None)
    else:
        # reasoning_content is a DeepSeek message extension.  Keeping it in
        # stored history is useful, but unrelated providers may reject it.
        for message in body.get("messages", []) or []:
            if isinstance(message, dict):
                message.pop("reasoning_content", None)
    if not is_google_generative_language_url(api_url):
        return body
    body.pop("enable_thinking", None)
    body.pop("thinking", None)
    return body


def supports_openai_responses_api(api_url: str) -> bool:
    try:
        return urlsplit(api_url or "").hostname == "api.openai.com"
    except ValueError:
        return False


def use_responses_api(config: dict | None, api_url: str = "") -> bool:
    if not config or config.get("llm_api_mode", "chat_completions") != "responses":
        return False
    return supports_openai_responses_api(api_url or config.get("llm_api_url", ""))
