TTS_CONFIG_KEYS = (
    "tts_preset",
    "tts_api_url",
    "tts_language",
    "tts_reference_character",
    "tts_streaming",
    "tts_temperature",
    "tts_translate_to_selected_language",
    "tts_use_reference_text",
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "llm_aux_api_url",
    "llm_aux_api_key",
    "llm_aux_model_id",
    "llm_aux_enable_thinking",
)


def tts_config_snapshot(config) -> dict:
    return {key: config.get(key, None) for key in TTS_CONFIG_KEYS} if config else {}


def memory_extraction_api_config(config, use_responses_api, chat_completions_api_url) -> tuple[str, str, str]:
    if not config:
        return "", "", ""
    api_url = str(config.get("llm_aux_api_url", "") or "").strip() or str(config.get("llm_api_url", "") or "").strip()
    api_key = str(config.get("llm_aux_api_key", "") or "").strip() or str(config.get("llm_api_key", "") or "").strip()
    model_id = str(config.get("llm_aux_model_id", "") or "").strip() or str(config.get("llm_model_id", "") or "").strip()
    if use_responses_api(api_url):
        api_url = chat_completions_api_url(api_url)
    return api_url, api_key, model_id
