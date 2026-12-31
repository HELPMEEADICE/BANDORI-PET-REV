from bandori_core import _pet_llm
from tests.native_llm import agent, fixture, plain, run_probe


OPENAI_COMPAT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def test_openai_compatible_headers_include_browser_identity_and_auth():
    with fixture(plain({"choices": [{"message": {"content": "ok"}}]})) as (port, requests):
        profile = {"api_url": f"http://127.0.0.1:{port}/v1", "api_key": "secret", "model_id": "mock"}
        assert _pet_llm.ProfileProbe(profile, False).wait() is True
    (_, headers, _), = requests
    assert headers.get_all("User-Agent") == [OPENAI_COMPAT_USER_AGENT]
    assert headers.get_all("Content-Type") == ["application/json"]
    assert headers.get_all("Authorization") == ["Bearer secret"]


def test_deepseek_chat_body_uses_official_thinking_parameters():
    body = {
        "model": "DeepSeek-V4-Pro",
        "enable_thinking": True,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "medium",
        "messages": [{
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "reasoning",
        }],
    }

    body = agent("body", body["messages"], "https://proxy.example/v1/chat/completions", body["model"])

    assert "enable_thinking" not in body
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "medium"
    assert body["messages"][0]["reasoning_content"] == "reasoning"


def test_non_deepseek_chat_body_drops_reasoning_message_extension():
    body = {
        "model": "other-model",
        "messages": [{
            "role": "assistant",
            "content": "answer",
            "reasoning_content": "reasoning",
        }],
    }

    body = agent("body", body["messages"], "https://proxy.example/v1/chat/completions", body["model"])

    assert "reasoning_content" not in body["messages"][0]


def test_aux_vision_request_uses_compatible_user_agent():
    answer = "用户正在编辑代码。"
    reply = plain({"choices": [{"message": {"content": "<think>private</think>" + answer}}]})
    with fixture(reply) as (port, requests):
        result = run_probe("llm_probe", dict(port=port, vision=True, key=True))
    assert result == answer
    (path, headers, request), = requests
    assert path == "/v1/chat/completions"
    assert headers["User-Agent"] == OPENAI_COMPAT_USER_AGENT
    assert headers["Authorization"] == "Bearer dummy"
    assert request["model"] == "vision-model"
    assert request["messages"][1]["content"][-1]["image_url"]["url"] == "data:image/png;base64,abc"
