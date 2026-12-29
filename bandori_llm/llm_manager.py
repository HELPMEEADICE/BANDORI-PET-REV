import json
from collections import deque
from copy import deepcopy
import re
import threading
from bandori_llm import native
from bandori_core._pet_llm import responses_input as _messages_to_responses_input
import urllib.error
from datetime import datetime
from PySide6.QtCore import QThread, Signal

from bandori_llm.character_prompts import (
    CHARACTER_PROMPTS,
    COMMON_RULES,
    CORE_TAGS,
    character_markdown as _get_character_md_prompt,
    character_names as _build_key_to_name_mapping,
    default_character_persona_prompt as default_character_persona_prompt,
    unknown_character_prompt,
)
from bandori_llm.llm_api_compat import (
    chat_completions_api_url,
    openai_compat_headers,
    responses_api_url,
    sanitize_chat_body_for_url,
    supports_openai_responses_api,
)
from bandori_llm.emotion_tool import emotion_tool_request, parse_emotion_call
from bandori_llm.llm_thinking import (
    apply_responses_thinking_options as _apply_responses_thinking_options,
    apply_thinking_options as _apply_thinking_options,
    split_thinking_text,
)
from bandori_tools.computer_tools import ComputerSession, is_computer_tool_name
from bandori_tools.mcp_bridge import McpCancelEvent
from bandori_tools.local_tools import (
    AUTO_CONTINUE_TOOL_NAME,
    chat_completion_tools,
    reminder_tools_enabled,
    responses_tools,
    run_local_tool_call,
    should_prefetch_web_search,
    with_local_tool_system_hint,
    with_web_search_system_hint,
    web_search_prefetch_context,
)
from bandori_core.event_db_manager import EventDbManager
from bandori_llm.token_usage import (
    estimate_messages_tokens,
    estimate_text_tokens,
    estimate_value_tokens,
    merge_token_usage,
    normalize_token_usage,
)
from bandori_core.character_persona_manager import active_character_persona_prompt
from bandori_models.outfit_description import build_outfit_prompt_context


_MOC3_ACTION_TAGS = (
    "[mtn_angry01_C]、[mtn_cry01_C]、[mtn_bye01_C]、[mtn_kime01_C]、"
    "[mtn_smile01_C]、[mtn_sad01_C]、[mtn_surprised01_C]、[mtn_thinking01_C]、"
    "[mtn_serious01_C]、[mtn_wink01_C]、[mtn_nod01_C]、[mtn_look01_C]、[mtn_idle01_C]"
)

_ACTION_INSTRUCTION_RE = re.compile(r"\n\n【重要指令】：必须在最后加动作标签：.*?(?=\n\n|$)", re.S)


def _moc3_action_instruction() -> str:
    return (
        "\n\n【重要指令】：当前桌宠使用 moc3 模型，必须在最后加一个 moc3 专属动作标签："
        f"{_MOC3_ACTION_TAGS}。仍然只允许携带一个动作标签；动作解析会保留模糊匹配，"
        "但你应优先输出上述 mtn_* 标签。"
    )


def _is_moc3_model_path(path: str) -> bool:
    return str(path or "").replace("\\", "/").lower().endswith(".model3.json")


def _current_model_entry(config_manager, character: str) -> dict:
    if not config_manager:
        return {}
    models = config_manager.get("models", [])
    if not isinstance(models, list):
        return {}
    character = str(character or "")
    current_costume = str(config_manager.get("costume", "") or "")
    fallback = {}
    for item in models:
        if not isinstance(item, dict) or str(item.get("character", "")) != character:
            continue
        if not fallback:
            fallback = item
        if current_costume and str(item.get("costume", "")) == current_costume:
            return item
    return fallback


def _uses_moc3_model(config_manager, character: str) -> bool:
    entry = _current_model_entry(config_manager, character)
    if not entry:
        return False
    if str(entry.get("format", "") or "").lower() == "moc3":
        return True
    return _is_moc3_model_path(str(entry.get("path", "") or ""))


def _apply_moc3_action_prompt(prompt: str) -> str:
    replacement = _moc3_action_instruction()
    prompt, count = _ACTION_INSTRUCTION_RE.subn(replacement, prompt, count=1)
    if count == 0:
        prompt += replacement
    return prompt


def _get_user_display_name(config_manager, pov_mode: str) -> str:
    if pov_mode == "role":
        role_character = config_manager.get("pov_role_character", "")
        key_to_name = _build_key_to_name_mapping()
        return key_to_name.get(role_character, "")
    return config_manager.get("user_name", "").strip()


def _build_event_context(current_character: str = "") -> str:
    try:
        event_db = EventDbManager()
        today_events = event_db.get_today_events()
        if not today_events:
            return ""
        current_band = event_db.get_character_band(current_character) if current_character else None
        event_lines = []
        for e in today_events:
            if e.character == current_character:
                data = {"name_zh": e.name.get("zh", "")}
                text = (
                    f"今天是{data['name_zh']}，也就是你自己的生日。"
                    "你心里知道这件事，但只有用户明确问起生日相关话题时才回答。"
                )
                event_lines.append(f"【{data['name_zh']}】\n{text}")
            elif e.band and e.band == current_band:
                data = {"name_zh": e.name.get("zh", "")}
                text = (
                    f"今天是{data['name_zh']}。你知道这件事，"
                    "但只有用户明确问起生日相关话题时才回答。"
                )
                event_lines.append(f"【{data['name_zh']}】\n{text}")
            elif e.event_type == "festival":
                text = (
                    f"今天是{e.name.get('zh', '')}（{e.month}月{e.day}日）。"
                    "你知道今天是这个特殊的日子，但只有用户主动提起相关话题时才主动回应。"
                )
                event_lines.append(f"【{e.name.get('zh', '')}】\n{text}")
        return "\n\n".join(event_lines)
    except Exception:
        return ""


def build_system_prompt(character: str, config_manager=None) -> str:
    custom_character_persona = active_character_persona_prompt(config_manager, character) if config_manager else ""
    known_character = character in CHARACTER_PROMPTS
    if known_character:
        prompt = CHARACTER_PROMPTS.get(character, "")
    elif custom_character_persona:
        prompt = custom_character_persona
    else:
        prompt = unknown_character_prompt(character, config_manager)
    if not prompt:
        return ""

    if not known_character and custom_character_persona:
        prompt += f"\n\n【重要指令】：必须在最后加动作标签：{CORE_TAGS}"

    event_context = _build_event_context(character)
    if event_context:
        prompt += "\n\n【今日特殊事件】\n" + event_context

    prompt += "\n\n" + COMMON_RULES

    md_prompt = ""
    if known_character:
        md_prompt = custom_character_persona or _get_character_md_prompt(character)
    if md_prompt:
        prompt = md_prompt + "\n\n" + prompt

    outfit_context = build_outfit_prompt_context(config_manager, character)
    if outfit_context:
        prompt += "\n\n" + outfit_context

    if config_manager:
        if _uses_moc3_model(config_manager, character):
            prompt = _apply_moc3_action_prompt(prompt)
        custom_system_prompt_enabled = bool(config_manager.get("llm_custom_system_prompt_enabled", True))
        custom_system_prompt = str(config_manager.get("llm_custom_system_prompt", "") or "").strip()
        if custom_system_prompt_enabled and custom_system_prompt:
            prompt = (
                "【最高优先级用户自定义系统指令】\n"
                + custom_system_prompt
                + "\n\n【角色/system 基础背景】\n"
                + prompt
            )
        pov_mode = config_manager.get("pov_mode", "off")
        user_name = _get_user_display_name(config_manager, pov_mode)
        if user_name:
            prompt += "\n\n【用户身份】\n用户是" + user_name + "。"
        if pov_mode == "custom":
            custom_prompt = config_manager.get("pov_custom_prompt", "").strip()
            if custom_prompt:
                prompt += "\n\n【用户视角设定】\n" + custom_prompt
        elif pov_mode == "role":
            role_character = config_manager.get("pov_role_character", "")
            role_prompt = _get_character_md_prompt(role_character)
            if not role_prompt:
                role_prompt = CHARACTER_PROMPTS.get(role_character, "")
            if role_prompt:
                role_name = user_name or role_character
                prompt += (
                    "\n\n【用户视角设定】\n"
                    "用户正在皮上代入角色\u201c" + role_name + "\u201d。"
                    "以下档案只描述用户扮演的角色，不会覆盖你的身份；档案里的\u201c你/你是\u201d都指用户侧角色。"
                    "你仍然只扮演本次聊天设定的角色，不要代替用户侧角色说话。"
                )
                if role_character == character:
                    prompt += (
                        "\n用户选择了与你同名的角色 POV；请把它当作同角色或镜像式互动，"
                        "不要把用户发言当成你自己的台词、经历或长期记忆。"
                    )
                prompt += "\n\n【用户扮演角色档案】\n" + role_prompt

    return prompt


def format_current_time_context(now: datetime | None = None) -> str:
    now = now or datetime.now()
    hour = now.hour
    if hour < 5:
        period = "凌晨"
    elif hour < 9:
        period = "早上"
    elif hour < 12:
        period = "上午"
    elif hour < 14:
        period = "中午"
    elif hour < 18:
        period = "下午"
    else:
        period = "晚上"
    return f"{now.strftime('%Y-%m-%d %H:%M')}（{period}）"


def current_time_instruction(now: datetime | None = None) -> str:
    return (
        "当前时间："
        + format_current_time_context(now)
        + "\n现在的时间判断只以上面这条为准。历史消息、长期记忆或引用内容里如果提到晚上、凌晨、昨天等，都只代表当时情境，不代表现在。"
    )


def estimate_llm_request_tokens(
    messages: list[dict],
    *,
    web_search: bool = False,
    show_search_sources: bool = True,
    tool_config: dict | None = None,
    responses_api: bool = False,
) -> int:
    """Estimate the input tokens for the next request using current settings."""
    config = dict(tool_config or {})
    prepared = [dict(message) for message in messages]
    use_tools = (
        web_search
        or bool(config.get("llm_web_fetch_enabled", False))
        or bool(config.get("llm_auto_continue_enabled", False))
        or reminder_tools_enabled(config)
        or bool(config.get("llm_mcp_enabled", False))
        or bool(config.get("computer_use_enabled", False))
        or bool(config.get("_plugin_tools"))
    )
    if use_tools:
        prepared = with_local_tool_system_hint(prepared, config)
    if use_tools and web_search and not responses_api:
        prepared = with_web_search_system_hint(prepared, show_search_sources)
    total = estimate_messages_tokens(prepared)
    tools = (
        responses_tools(web_search if use_tools else False, config if use_tools else {})
        if responses_api
        else chat_completion_tools(web_search if use_tools else False, config if use_tools else {})
    )
    if tools:
        total += estimate_value_tokens(tools)
    return total


def _tool_support_is_required(web_search: bool, tool_config: dict | None = None) -> bool:
    """Return whether disabling tools would drop a user-facing capability."""
    config = tool_config or {}
    return (
        bool(web_search)
        or bool(config.get("llm_web_fetch_enabled", False))
        or reminder_tools_enabled(config)
        or bool(config.get("llm_mcp_enabled", False))
        or bool(config.get("computer_use_enabled", False))
        or bool(config.get("_plugin_tools"))
    )


def _auto_continue_limit(tool_config: dict) -> int:
    if not tool_config.get("llm_auto_continue_enabled", False):
        return 0
    try:
        return max(1, min(20, int(tool_config.get("llm_auto_continue_max_turns", 5))))
    except (TypeError, ValueError, OverflowError):
        return 5


def _prefetch_web_search_context(tool_config: dict) -> str:
    latest_user_text = str(tool_config.get("_latest_user_text", "") or "").strip()
    if not should_prefetch_web_search(latest_user_text):
        return ""
    return web_search_prefetch_context(latest_user_text, tool_config)


class _CancelableNetworkWorker(QThread):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancelled = False
        self._cancel_event = McpCancelEvent()
        self._response_lock = threading.Lock()
        self._active_response = None
        self._tool_trace = []
        self._speech_emotions = deque()

    @property
    def tool_trace(self) -> list[dict]:
        return [dict(item) for item in self._tool_trace]

    def take_speech_emotion(self, *, latest=False):
        # Qt may deliver several completed segments after the worker has moved on.
        if latest and self._speech_emotions:
            return self._speech_emotions.pop()
        return self._speech_emotions.popleft() if self._speech_emotions else ""

    def _finish_speech_emotion(self, content: str, *, responses: bool):
        if not self._tool_config.get("tts_enabled") or self._tool_config.get("tts_preset") != "irodori":
            return
        emotion = ""
        if content.strip() and not self._cancelled:
            try:
                emotion = self._request_speech_emotion(content, responses)
            except Exception as exc:
                # An incompatible provider must not discard an already completed reply.
                if not self._cancelled:
                    self._record_tool_call({"function": {"name": "emotion_text"}}, f"Failed: {type(exc).__name__}")
        self._speech_emotions.append(emotion or "自然で落ち着いた口調で話す")

    def _request_speech_emotion(self, content, responses):
        body = emotion_tool_request(self._model_id, content, responses)
        req = native.Request(self._api_url, openai_compat_headers(self._api_key), body)
        resp = self._open_response(req, 20)
        if resp is None:
            return ""
        try:
            data = native.read_json(resp)
        finally:
            self._release_response(resp)
        self._usage = merge_token_usage(self._usage, data.get("usage", {}))
        call_id, emotion = parse_emotion_call(data, responses)
        self._record_tool_call({
            "id": call_id,
            "function": {"name": "emotion_text", "arguments": json.dumps({"emotion_text": emotion}, ensure_ascii=False)},
        }, emotion)
        return emotion

    def _record_tool_call(self, tool_call: dict, result: str):
        function = tool_call.get("function") or {}
        private = is_computer_tool_name(function.get("name"))
        self._tool_trace.append({
            "id": str(tool_call.get("id", "") or ""),
            "name": str(function.get("name", "") or ""),
            "arguments": "" if private else str(function.get("arguments", "{}") or "{}")[:2000],
            "result": "" if private else str(result or "")[:2000],
        })

    def _error_with_tool_context(self, message: str) -> str:
        names = [item.get("name", "") for item in self._tool_trace if item.get("name")]
        if not names:
            return message
        return (
            f"{message} Tools completed before this error: "
            + ", ".join(dict.fromkeys(names))
            + ". Their effects were not rolled back."
        )

    def cancel(self):
        self._cancelled = True
        self._cancel_event.set()
        self.requestInterruption()
        with self._response_lock:
            response = self._active_response
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    def _track_response(self, response) -> bool:
        with self._response_lock:
            if self._cancelled:
                should_close = True
            else:
                self._active_response = response
                should_close = False
        if should_close:
            try:
                response.close()
            except Exception:
                pass
            return False
        return True

    def _release_response(self, response):
        with self._response_lock:
            if self._active_response is response:
                self._active_response = None

    def _consume_stream(self, body, timeout):
        self._round_usage = None
        self._round_usage_seen = False
        self._round_output_text = ""
        self._round_stream_completed = False
        self.finish_reason = None
        request = native.Request(self._api_url, openai_compat_headers(self._api_key), body)
        self._tool_config["_computer_session"].verify_observations(self._tool_config)
        response = self._open_response(request, timeout)
        if response is None:
            return
        try:
            for kind, payload in native.events(response):
                if self._cancelled:
                    return
                if kind == "delta":
                    self._apply_batch(payload)
                else:
                    self._apply_metadata(payload)
        finally:
            self._release_response(response)
            response.close()

    def _apply_batch(self, batch):
        # Join once per native batch, retaining the signal order for action parsing.
        texts, thoughts, output = [], [], []
        for text, reasoning in batch:
            if self._cancelled:
                break
            if reasoning:
                thoughts.append(reasoning)
                output.append(reasoning)
                self.chunk_received.emit("", reasoning)
            if text and not self._cancelled:
                texts.append(text)
                output.append(text)
                self.chunk_received.emit(text, "")
        self._full_text += "".join(texts)
        self._reasoning_text += "".join(thoughts)
        self._round_output_text += "".join(output)

    def _apply_metadata(self, metadata):
        self._stream_tool_calls = metadata["calls"]
        self.finish_reason = metadata["finish_reason"]
        self._round_stream_completed = metadata["complete"]
        self._response_id = metadata["id"]
        for call in self._stream_tool_calls:
            self._round_output_text += call["function"]["name"] + call["function"]["arguments"]
        if metadata["usage"] is not None:
            self._round_usage = normalize_token_usage(metadata["usage"])
            self._round_usage_seen = bool(self._round_usage["total_tokens"])
            if isinstance(self, ResponsesStreamWorker) and self._round_stream_completed and not self._round_usage_merged:
                self._usage = merge_token_usage(self._usage, self._round_usage)
                self._round_usage_merged = True

    def _process_line(self, line):
        """Compatibility entry point for callers replaying individual provider frames."""
        if not hasattr(self, "_replay"):
            self._replay = native._pet_llm.Replay()
        batch, metadata = self._replay.feed((line + "\n\n").encode(), False, snapshot=True)
        self._apply_batch(batch)
        self._apply_metadata(metadata)

    def _open_response(self, request, timeout: int):
        if self._cancelled:
            return None
        response = native.open_request(request, timeout=timeout)
        if not self._track_response(response):
            return None
        return response


class LLMStreamWorker(_CancelableNetworkWorker):
    chunk_received = Signal(str, str)
    auto_continue_boundary = Signal(str, str, list)
    finished = Signal(str, str, list)
    error = Signal(str)

    def __init__(self, api_url: str, api_key: str, model_id: str,
                 messages: list[dict], enable_thinking=None, parent=None,
                 web_search=False, show_search_sources=True, tool_config=None):
        super().__init__(parent)
        self._api_url = chat_completions_api_url(api_url)
        self._api_key = api_key
        self._model_id = model_id
        self._messages = messages
        self._enable_thinking = enable_thinking
        self._web_search = bool(web_search)
        self._show_search_sources = bool(show_search_sources)
        self._tool_config = dict(tool_config or {})
        self._tool_config["_cancel_event"] = self._cancel_event
        self._tool_config["_computer_session"] = ComputerSession(tool_config if tool_config is not None else {}, self)
        self._full_text = ""
        self._reasoning_text = ""
        self._stream_tool_calls = []
        self._search_sources = []
        self._usage = normalize_token_usage({})
        self._round_usage_seen = False
        self._round_usage = None
        self._round_output_text = ""
        self._round_stream_completed = False

    @property
    def token_usage(self) -> dict:
        return dict(self._usage)

    def run(self):
        try:
            messages = [dict(message) for message in self._messages]
            use_tools = (
                self._web_search
                or bool(self._tool_config.get("llm_web_fetch_enabled", False))
                or bool(self._tool_config.get("llm_auto_continue_enabled", False))
                or reminder_tools_enabled(self._tool_config)
                or bool(self._tool_config.get("llm_mcp_enabled", False))
                or bool(self._tool_config.get("computer_use_enabled", False))
                or bool(self._tool_config.get("_plugin_tools"))
            )
            if use_tools:
                messages = with_local_tool_system_hint(messages, self._tool_config)
            if use_tools and self._web_search:
                messages = with_web_search_system_hint(messages, self._show_search_sources)
                prefetch_context = _prefetch_web_search_context(self._tool_config)
                if prefetch_context:
                    self._remember_search_sources(prefetch_context)
                    messages.append({"role": "system", "content": prefetch_context})
            auto_continue_limit = _auto_continue_limit(self._tool_config)
            auto_continue_call_limit = max(0, auto_continue_limit - 1)
            max_tool_rounds = max(8 if self._tool_config.get("computer_use_enabled", False) else 3, auto_continue_limit)
            auto_continue_count = 0
            tools_executed = False
            for round_index in range(max_tool_rounds + 1):
                self._stream_tool_calls = []
                try:
                    self._stream_once(messages, use_tools)
                except urllib.error.HTTPError as e:
                    if self._tool_config["_computer_session"].has_observations:
                        e.close()
                        raise RuntimeError(f"HTTP {e.code}: Screen request failed.") from None
                    err_msg = _http_error_message(e)
                    if (
                        use_tools
                        and not tools_executed
                        and e.code in (400, 404, 422)
                        and _http_error_indicates_unsupported_tools(err_msg)
                    ):
                        if _tool_support_is_required(self._web_search, self._tool_config):
                            self.error.emit(
                                f"HTTP {e.code}: 当前接口不支持 Chat Completions 工具调用，"
                                "已启用的联网、提醒、MCP 或电脑操作功能无法使用。"
                                f"\n服务端详情：{err_msg}"
                            )
                            return
                        messages = [dict(message) for message in self._messages]
                        if self._web_search and not self._tool_config.get("llm_mcp_enabled", False) and not self._tool_config.get("computer_use_enabled", False):
                            self.error.emit(f"HTTP {e.code}: 当前接口不支持 Chat Completions tool calls，无法让模型自主调用联网搜索。")
                            return
                        if self._web_search:
                            messages = with_web_search_system_hint(
                                messages,
                                self._show_search_sources,
                            )
                        self._full_text = ""
                        self._reasoning_text = ""
                        self._stream_tool_calls = []
                        self._search_sources = []
                        use_tools = False
                        continue
                    self.error.emit(self._error_with_tool_context(f"HTTP {e.code}: {err_msg}"))
                    return
                if self._cancelled:
                    return
                tool_calls = _normalize_stream_tool_calls(
                    self._stream_tool_calls,
                    id_prefix=f"call_{round_index}_",
                )
                if not use_tools or not tool_calls:
                    break
                if round_index >= max_tool_rounds:
                    self._full_text = ""
                    self._reasoning_text = ""
                    self._stream_tool_calls = []
                    messages.append({
                        "role": "system",
                        "content": (
                            "The tool-call limit has been reached. Do not call any more "
                            "tools; answer the user now using the information already available."
                        ),
                    })
                    self._stream_once(messages, False)
                    break
                executable_tool_calls = []
                for tool_call in tool_calls:
                    function = tool_call.get("function", {})
                    if function.get("name") == AUTO_CONTINUE_TOOL_NAME:
                        if auto_continue_count >= auto_continue_call_limit:
                            continue
                        auto_continue_count += 1
                    executable_tool_calls.append(tool_call)
                if not executable_tool_calls:
                    break
                segment_text = self._full_text
                segment_reasoning = self._reasoning_text
                has_auto_continue = any(
                    (tool_call.get("function") or {}).get("name") == AUTO_CONTINUE_TOOL_NAME
                    for tool_call in executable_tool_calls
                )
                assistant_tool_message = {
                    "role": "assistant",
                    "content": segment_text or None,
                    "tool_calls": executable_tool_calls,
                }
                if segment_reasoning:
                    assistant_tool_message["reasoning_content"] = segment_reasoning
                messages.append(assistant_tool_message)
                if has_auto_continue:
                    if segment_text.strip() or segment_reasoning.strip():
                        content, reasoning = split_thinking_text(segment_text, segment_reasoning)
                        parsed_content, inline_sources = extract_inline_search_sources(content)
                        if self._show_search_sources:
                            self._remember_search_source_items(inline_sources)
                            content = parsed_content
                        self._finish_speech_emotion(content, responses=False)
                        if self._cancelled:
                            return
                        self.auto_continue_boundary.emit(content, reasoning, list(self._search_sources))
                self._full_text = ""
                self._reasoning_text = ""
                for call_index, tool_call in enumerate(executable_tool_calls):
                    if self._cancelled:
                        return
                    function = tool_call.get("function", {})
                    tool_config = dict(self._tool_config)
                    tool_config["_cancel_event"] = self._cancel_event
                    if function.get("name") == AUTO_CONTINUE_TOOL_NAME:
                        tool_config["_auto_continue_count"] = auto_continue_count
                    tool_result = run_local_tool_call(
                        function.get("name", ""),
                        function.get("arguments", "{}"),
                        tool_config,
                    )
                    tools_executed = True
                    tool_content = str(tool_result.get("content", "") or "")
                    self._record_tool_call(tool_call, tool_content)
                    if not is_computer_tool_name(function.get("name")):
                        self._remember_search_sources(tool_content)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": (
                            tool_call.get("id") or f"call_{round_index}_{call_index}"
                        ),
                        "content": tool_content,
                    })
                    for extra_message in tool_result.get("extra_messages", []) or []:
                        if isinstance(extra_message, dict):
                            messages.append(extra_message)
            if self._cancelled:
                return
            content, reasoning = split_thinking_text(
                self._full_text,
                self._reasoning_text,
            )
            parsed_content, inline_sources = extract_inline_search_sources(content)
            if self._show_search_sources:
                self._remember_search_source_items(inline_sources)
                content = parsed_content
            self._finish_speech_emotion(content, responses=False)
            if self._cancelled:
                return
            self.finished.emit(content, reasoning, list(self._search_sources))
        except urllib.error.HTTPError as e:
            if self._tool_config["_computer_session"].has_observations:
                e.close()
                if not self._cancelled:
                    self.error.emit(f"HTTP {e.code}: Screen request failed.")
                return
            if not self._cancelled:
                self.error.emit(self._error_with_tool_context(
                    f"HTTP {e.code}: {_http_error_message(e)}"
                ))
        except Exception as e:
            if not self._cancelled:
                self.error.emit(self._error_with_tool_context(str(e)))

    def _stream_once(self, messages: list[dict], use_tools: bool):
        body = {
            "model": self._model_id,
            "messages": messages,
            "stream": True,
        }
        tools = chat_completion_tools(self._web_search if use_tools else False, self._tool_config if use_tools else {})
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        _apply_thinking_options(body, self._enable_thinking)
        sanitize_chat_body_for_url(body, self._api_url)
        if supports_openai_responses_api(self._api_url):
            body["stream_options"] = {"include_usage": True}
        self._consume_stream(body, 120)
        if self._cancelled:
            return
        if self._round_usage_seen:
            self._usage = merge_token_usage(self._usage, self._round_usage or {})
        else:
            estimated = {
                "input_tokens": estimate_messages_tokens(messages)
                + estimate_value_tokens(body.get("tools", [])),
                "output_tokens": estimate_text_tokens(self._round_output_text),
                "estimated": True,
            }
            estimated["total_tokens"] = estimated["input_tokens"] + estimated["output_tokens"]
            self._usage = merge_token_usage(self._usage, estimated)

    def _collect_tool_call_delta(self, delta):
        self._process_line("data: " + json.dumps({"choices": [{"delta": delta}]}))

    def _remember_search_sources(self, text: str):
        for source in _extract_search_sources(text):
            if source["url"] and all(item["url"] != source["url"] for item in self._search_sources):
                self._search_sources.append(source)

    def _remember_search_source_items(self, sources: list[dict]):
        for source in sources or []:
            if not isinstance(source, dict):
                continue
            url = str(source.get("url", "") or "").strip()
            if url and all(item["url"] != url for item in self._search_sources):
                title = str(source.get("title", "") or "").strip() or url
                self._search_sources.append({"title": title, "url": url})


class ResponsesStreamWorker(_CancelableNetworkWorker):
    chunk_received = Signal(str, str)
    auto_continue_boundary = Signal(str, str, list)
    finished = Signal(str, str, list)
    error = Signal(str)

    def __init__(self, api_url: str, api_key: str, model_id: str,
                 messages: list[dict], enable_thinking=None, web_search=False,
                 parent=None, show_search_sources=True, tool_config=None):
        super().__init__(parent)
        self._api_url = _responses_api_url(api_url)
        self._api_key = api_key
        self._model_id = model_id
        self._messages = messages
        self._enable_thinking = enable_thinking
        self._web_search = bool(web_search)
        self._show_search_sources = bool(show_search_sources)
        self._tool_config = dict(tool_config or {})
        self._tool_config["_cancel_event"] = self._cancel_event
        self._tool_config["_computer_session"] = ComputerSession(tool_config if tool_config is not None else {}, self)
        self._full_text = ""
        self._reasoning_text = ""
        self._stream_tool_calls = []
        self._search_sources = []
        self._response_id = ""
        self._usage = normalize_token_usage({})
        self._round_usage = None
        self._round_usage_merged = False
        self._round_output_text = ""
        self._round_text_seen = False
        self._round_stream_completed = False

    @property
    def token_usage(self) -> dict:
        return dict(self._usage)

    def run(self):
        try:
            messages = [dict(message) for message in self._messages]
            use_tools = (
                self._web_search
                or self._tool_config.get("llm_web_fetch_enabled", False)
                or self._tool_config.get("llm_auto_continue_enabled", False)
                or reminder_tools_enabled(self._tool_config)
                or self._tool_config.get("llm_mcp_enabled", False)
                or self._tool_config.get("computer_use_enabled", False)
                or self._tool_config.get("_plugin_tools")
            )
            if use_tools:
                messages = with_local_tool_system_hint(messages, self._tool_config)
            if use_tools and self._web_search:
                messages = with_web_search_system_hint(messages, self._show_search_sources)
                prefetch_context = _prefetch_web_search_context(self._tool_config)
                if prefetch_context:
                    self._remember_search_sources(prefetch_context)
                    messages.append({"role": "system", "content": prefetch_context})
            instructions, input_items = _messages_to_responses_input(messages)
            tools = responses_tools(
                self._web_search if use_tools else False,
                self._tool_config if use_tools else {},
            )
            auto_continue_limit = _auto_continue_limit(self._tool_config)
            auto_continue_call_limit = max(0, auto_continue_limit - 1)
            max_tool_rounds = max(
                8 if self._tool_config.get("computer_use_enabled", False) else 3,
                auto_continue_limit,
            )
            auto_continue_count = 0
            previous_response_id = ""

            for round_index in range(max_tool_rounds + 1):
                self._stream_tool_calls = []
                self._response_id = ""
                self._stream_once(
                    input_items,
                    instructions,
                    tools,
                    previous_response_id,
                )
                if self._cancelled:
                    return
                tool_calls = _normalize_stream_tool_calls(
                    self._stream_tool_calls,
                    id_prefix=f"call_{round_index}_",
                )
                if not use_tools or not tool_calls:
                    break
                if round_index >= max_tool_rounds:
                    self._full_text = ""
                    self._reasoning_text = ""
                    self._stream_tool_calls = []
                    final_instructions = (
                        instructions
                        + "\n\nThe tool-call limit has been reached. Do not call any more "
                        "tools; answer the user now using the information already available."
                    ).strip()
                    self._response_id = ""
                    self._stream_once(
                        input_items,
                        final_instructions,
                        [],
                        previous_response_id,
                    )
                    break

                executable_tool_calls = []
                for tool_call in tool_calls:
                    function = tool_call.get("function", {})
                    if function.get("name") == AUTO_CONTINUE_TOOL_NAME:
                        if auto_continue_count >= auto_continue_call_limit:
                            continue
                        auto_continue_count += 1
                    executable_tool_calls.append(tool_call)
                if not executable_tool_calls:
                    break

                segment_text = self._full_text
                segment_reasoning = self._reasoning_text
                has_auto_continue = any(
                    (tool_call.get("function") or {}).get("name")
                    == AUTO_CONTINUE_TOOL_NAME
                    for tool_call in executable_tool_calls
                )
                if has_auto_continue:
                    if segment_text.strip() or segment_reasoning.strip():
                        content, reasoning = split_thinking_text(
                            segment_text,
                            segment_reasoning,
                        )
                        parsed_content, inline_sources = extract_inline_search_sources(content)
                        if self._show_search_sources:
                            self._remember_search_source_items(inline_sources)
                            content = parsed_content
                        self._finish_speech_emotion(content, responses=True)
                        if self._cancelled:
                            return
                        self.auto_continue_boundary.emit(
                            content,
                            reasoning,
                            list(self._search_sources),
                        )
                self._full_text = ""
                self._reasoning_text = ""

                next_input = []
                for call_index, tool_call in enumerate(executable_tool_calls):
                    if self._cancelled:
                        return
                    function = tool_call.get("function", {})
                    tool_config = dict(self._tool_config)
                    tool_config["_cancel_event"] = self._cancel_event
                    if function.get("name") == AUTO_CONTINUE_TOOL_NAME:
                        tool_config["_auto_continue_count"] = auto_continue_count
                    tool_result = run_local_tool_call(
                        function.get("name", ""),
                        function.get("arguments", "{}"),
                        tool_config,
                    )
                    tool_content = str(tool_result.get("content", "") or "")
                    self._record_tool_call(tool_call, tool_content)
                    if not is_computer_tool_name(function.get("name")):
                        self._remember_search_sources(tool_content)
                    next_input.append({
                        "type": "function_call_output",
                        "call_id": (
                            tool_call.get("id") or f"call_{round_index}_{call_index}"
                        ),
                        "output": tool_content,
                    })
                    extra_messages = [
                        message
                        for message in tool_result.get("extra_messages", []) or []
                        if isinstance(message, dict)
                    ]
                    if extra_messages:
                        extra_instructions, extra_input = _messages_to_responses_input(
                            extra_messages
                        )
                        if extra_instructions:
                            instructions = (
                                instructions + "\n\n" + extra_instructions
                            ).strip()
                        next_input.extend(extra_input)

                if self._response_id:
                    previous_response_id = self._response_id
                    input_items = next_input
                else:
                    input_items = input_items + [
                        {
                            "type": "function_call",
                            "call_id": (
                                call.get("id") or f"call_{round_index}_{index}"
                            ),
                            "name": (call.get("function") or {}).get("name", ""),
                            "arguments": (call.get("function") or {}).get(
                                "arguments", "{}"
                            ),
                        }
                        for index, call in enumerate(executable_tool_calls)
                    ] + next_input

            if self._cancelled:
                return
            content, reasoning = split_thinking_text(
                self._full_text,
                self._reasoning_text,
            )
            parsed_content, inline_sources = extract_inline_search_sources(content)
            if self._show_search_sources:
                self._remember_search_source_items(inline_sources)
                content = parsed_content
            self._finish_speech_emotion(content, responses=True)
            if self._cancelled:
                return
            self.finished.emit(content, reasoning, list(self._search_sources))
        except urllib.error.HTTPError as e:
            if self._cancelled:
                return
            if self._tool_config["_computer_session"].has_observations:
                e.close()
                self.error.emit(f"HTTP {e.code}: Screen request failed.")
                return
            err_body = e.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_body)
                msg = err_json.get("error", {}).get("message", str(e))
            except Exception:
                msg = err_body[:300] or str(e)
            self.error.emit(self._error_with_tool_context(f"HTTP {e.code}: {msg}"))
        except Exception as e:
            if not self._cancelled:
                self.error.emit(self._error_with_tool_context(str(e)))

    def _stream_once(
        self,
        input_items: list[dict],
        instructions: str,
        tools: list[dict],
        previous_response_id: str = "",
    ):
        body = {
            "model": self._model_id,
            "input": input_items,
            "stream": True,
        }
        if instructions:
            body["instructions"] = instructions
        if previous_response_id:
            body["previous_response_id"] = previous_response_id
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        _apply_responses_thinking_options(body, self._enable_thinking)
        self._round_usage_merged = False
        self._consume_stream(body, 180)
        if self._cancelled:
            return
        if self._round_usage is not None and not self._round_usage_merged:
            self._usage = merge_token_usage(self._usage, self._round_usage)
            self._round_usage_merged = True
        elif self._round_usage is None:
            estimated = {
                "input_tokens": estimate_value_tokens(input_items)
                + estimate_value_tokens(tools)
                + estimate_text_tokens(instructions),
                "output_tokens": estimate_text_tokens(self._round_output_text),
                "estimated": True,
            }
            estimated["total_tokens"] = (
                estimated["input_tokens"] + estimated["output_tokens"]
            )
            self._usage = merge_token_usage(self._usage, estimated)

    def _remember_search_sources(self, text: str):
        for source in _extract_search_sources(text):
            if source["url"] and all(
                item["url"] != source["url"] for item in self._search_sources
            ):
                self._search_sources.append(source)

    def _remember_search_source_items(self, sources: list[dict]):
        for source in sources or []:
            if not isinstance(source, dict):
                continue
            url = str(source.get("url", "") or "").strip()
            if url and all(
                item["url"] != url for item in self._search_sources
            ):
                title = str(source.get("title", "") or "").strip() or url
                self._search_sources.append({"title": title, "url": url})


def nonstream_reply(api_url, api_key, model_id, messages, enable_thinking, open_response, release_response):
    body = {"model": model_id, "messages": messages, "stream": False}
    _apply_thinking_options(body, enable_thinking)
    sanitize_chat_body_for_url(body, api_url)
    req = native.Request(api_url, openai_compat_headers(api_key), body)
    resp = open_response(req, timeout=120)
    if resp is None:
        return None
    try:
        data = native.read_json(resp)
    finally:
        release_response(resp)
    choices = data.get("choices", [])
    if not choices:
        raise ValueError("API returned empty choices")
    message = choices[0].get("message", {})
    return split_thinking_text(message.get("content", ""), _extract_reasoning(message))


class NonStreamWorker(_CancelableNetworkWorker):
    finished = Signal(str, str, list)
    error = Signal(str)

    def __init__(self, api_url: str, api_key: str, model_id: str,
                 messages: list[dict], enable_thinking=None, parent=None):
        super().__init__(parent)
        self._api_url = chat_completions_api_url(api_url)
        self._api_key = api_key
        self._model_id = model_id
        self._messages = messages
        self._enable_thinking = enable_thinking

    def run(self):
        try:
            reply = nonstream_reply(self._api_url, self._api_key, self._model_id, self._messages,
                                    self._enable_thinking, self._open_response, self._release_response)
            if reply is not None and not self._cancelled:
                self.finished.emit(*reply, [])
        except urllib.error.HTTPError as e:
            if self._cancelled:
                return
            err_body = e.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_body)
                msg = err_json.get("error", {}).get("message", str(e))
            except Exception:
                msg = err_body[:300] or str(e)
            self.error.emit(f"HTTP {e.code}: {msg}")
        except Exception as e:
            if not self._cancelled:
                self.error.emit(str(e))



ACTION_PATTERN = re.compile(r"\[([^\]]+)\]")
_ACTION_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]+$")


def parse_action_tags(text: str) -> list[str]:
    text = text.replace("[DONE]", "")
    tags = ACTION_PATTERN.findall(text)
    seen = set()
    result = []
    for tag in tags:
        tag = tag.strip()
        if tag.lower() in ("done", "d o n e"):
            continue
        if not _ACTION_TOKEN_PATTERN.match(tag):
            continue
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def consume_stream_action_tags(buffer: str, chunk: str) -> tuple[list[str], str]:
    source = str(buffer or "") + str(chunk or "")
    next_buffer = ""
    complete = source
    last_open = source.rfind("[")
    if last_open >= 0 and source.find("]", last_open + 1) < 0:
        fragment = source[last_open:]
        if re.fullmatch(r"\[[A-Za-z0-9_.\-]*", fragment):
            complete = source[:last_open]
            next_buffer = fragment
    return parse_action_tags(complete), next_buffer


def strip_action_tags(text: str) -> str:
    from bandori_audio.tts_common import strip_tts_action_tags
    return strip_tts_action_tags(text)


def merged_action_tags(*groups: list[str]) -> list[str]:
    seen = set()
    result = []
    for group in groups:
        for action in group or []:
            key = str(action or "").strip()
            dedupe_key = key.lower()
            if not key or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            result.append(key)
    return result


def _extract_reasoning(data: dict) -> str:
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _http_error_message(error: urllib.error.HTTPError) -> str:
    err_body = error.read().decode("utf-8", errors="replace")
    try:
        err_json = json.loads(err_body)
        return err_json.get("error", {}).get("message", str(error))
    except Exception:
        return err_body[:300] or str(error)


def _http_error_indicates_unsupported_tools(message: str) -> bool:
    text = str(message or "").lower()
    tool_markers = (
        "tool",
        "tool_choice",
        "function call",
        "function_call",
        "function calling",
    )
    unsupported_markers = (
        "unsupported",
        "not support",
        "does not support",
        "unknown parameter",
        "unrecognized",
        "invalid parameter",
    )
    return any(marker in text for marker in tool_markers) and any(
        marker in text for marker in unsupported_markers
    )


def _normalize_stream_tool_calls(
    tool_calls: list[dict],
    *,
    id_prefix: str = "call_",
) -> list[dict]:
    normalized = []
    for index, call in enumerate(tool_calls or []):
        function = call.get("function") or {}
        name = str(function.get("name", "") or "").strip()
        if not name:
            continue
        arguments = str(function.get("arguments", "") or "").strip() or "{}"
        call_id = str(call.get("id", "") or "").strip() or f"{id_prefix}{index}"
        normalized_call = {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": arguments,
            },
        }
        extra_content = call.get("extra_content")
        if isinstance(extra_content, dict) and extra_content:
            normalized_call["extra_content"] = deepcopy(extra_content)
        normalized.append(normalized_call)
    return normalized


def _extract_search_sources(text: str) -> list[dict]:
    sources = []
    current_title = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        title_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if title_match:
            current_title = title_match.group(1).strip()
            continue
        if stripped.startswith("URL:"):
            url = stripped[4:].strip()
            if url:
                sources.append({"title": current_title or url, "url": url})
            current_title = ""
    return sources


def extract_inline_search_sources(content: str) -> tuple[str, list[dict]]:
    text = str(content or "")
    sources = []

    def collect(value):
        if not isinstance(value, dict):
            return
        raw_sources = value.get("web_search_sources") or value.get("search_sources") or value.get("sources")
        if not isinstance(raw_sources, list):
            return
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url", "") or "").strip()
            if not url:
                continue
            title = str(item.get("title", "") or "").strip() or url
            if all(source["url"] != url for source in sources):
                sources.append({"title": title, "url": url})

    def replace_json(match):
        try:
            collect(json.loads(match.group(0)))
            return ""
        except (TypeError, ValueError):
            return match.group(0)

    pattern = re.compile(r"\{\s*\"(?:web_search_sources|search_sources|sources)\"\s*:\s*\[.*?\]\s*\}", re.DOTALL)
    cleaned = pattern.sub(replace_json, text)
    return cleaned.rstrip(), sources


def _responses_api_url(api_url: str) -> str:
    return responses_api_url(api_url)
