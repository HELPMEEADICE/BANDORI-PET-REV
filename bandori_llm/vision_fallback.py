from bandori_llm import native

from bandori_llm.llm_api_compat import (
    chat_completions_api_url,
    openai_compat_headers,
    sanitize_chat_body_for_url,
)
from bandori_llm.llm_thinking import apply_thinking_options, split_thinking_text


def _strip_thinking_text(text: str, reasoning: str = "") -> str:
    clean, _reasoning = split_thinking_text(text, reasoning)
    return clean


def analyze_images_with_aux_model(
    api_url: str,
    api_key: str,
    model_id: str,
    image_data_urls: list[str],
    user_text: str = "",
    enable_thinking=None,
    timeout: int = 120,
    worker=None,
) -> str:
    image_data_urls = [url for url in image_data_urls if url]
    if not api_url or not model_id or not image_data_urls:
        return ""

    prompt = (
        "你是视觉理解助手。请根据图片内容和用户原始问题，提取主模型回答所需的视觉信息。"
        "只输出客观、紧凑的中文观察结果；如果用户问题需要读字、识别界面、描述人物、比较差异或定位元素，"
        "请把相关细节写清楚。不要编造看不到的内容。"
    )
    user_prompt = "用户原始问题：\n" + (user_text or "请看这张图片。")
    content = [{"type": "text", "text": user_prompt}]
    content.extend({"type": "image_url", "image_url": {"url": url}} for url in image_data_urls)
    body = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": content},
        ],
        "stream": False,
    }
    apply_thinking_options(body, enable_thinking)
    request_url = chat_completions_api_url(api_url)
    sanitize_chat_body_for_url(body, request_url)
    headers = openai_compat_headers(api_key)
    req = native.Request(request_url, headers, body)
    resp = worker.open_url(req, timeout=timeout) if worker is not None else native.open_request(req, timeout=timeout)
    if resp is None:
        return ""
    try:
        data = native.read_json(resp)
    finally:
        if worker is not None:
            worker._release_response(resp)
    choices = data.get("choices", [])
    if not choices:
        return ""
    message = choices[0].get("message", {})
    reasoning = next(
        (
            message.get(key)
            for key in ("reasoning_content", "reasoning", "thinking")
            if isinstance(message.get(key), str) and message.get(key)
        ),
        "",
    )
    return _strip_thinking_text(message.get("content", ""), reasoning)
