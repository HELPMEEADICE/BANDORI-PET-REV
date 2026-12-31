"""Compare a clean legacy checkout against the compiled Rust AI engine offline.

Build the probe with cargo build --locked --release -p pet-agent --example
agent_probe --manifest-path native/chat/Cargo.toml. Pass --baseline pointing
to the pre-migration checkout with its own release Python extensions.
"""
import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch


def cases(baseline):
    sys.path.insert(0, str(baseline))
    from bandori_core import event_db_manager, i18n_manager, relationship_memory
    from bandori_llm import emotion_tool, llm_manager, llm_thinking, token_usage

    for module in (llm_manager, token_usage, emotion_tool, event_db_manager, relationship_memory, i18n_manager):
        if not Path(module.__file__).resolve().is_relative_to(baseline):
            raise RuntimeError(f"Not the requested baseline: {module.__name__}")

    class Day(date):
        selected = date(2025, 1, 2)

        @classmethod
        def today(cls):
            return cls.selected

    def prompts():
        for character in [*llm_manager.CHARACTER_PROMPTS, "unknown", "custom_pet", ""]:
            yield character, {}, Day.selected
        for day in (date(2025, 7, 14), date(2025, 1, 1), date(2025, 12, 25)):
            for character in ("kasumi", "arisa", "unknown"):
                yield character, {}, day
        for character in ("kasumi", "custom_pet"):
            model = {"character": character, "format": "moc3", "costume": "example"}
            for profile in [
                {"character_persona_active": {character: "test"},
                 "character_persona_presets": {character: [{"id": "test", "prompt": " New persona "}]}},
                {"models": [model], "character": character, "costume": "example"},
                {"llm_custom_system_prompt": "特殊指令", "user_name": " 测试 "},
                {"llm_custom_system_prompt": "特殊指令", "llm_custom_system_prompt_enabled": False},
                {"pov_mode": "custom", "pov_custom_prompt": "专属身份"},
                {"pov_mode": "role", "pov_role_character": "kasumi"},
                {"pov_mode": "role", "pov_role_character": "arisa"},
                {"llm_live2d_outfit_recognition_enabled": True, "models": [model]},
                {"llm_live2d_outfit_recognition_enabled": True, "models": [model],
                 "outfit_descriptions": {"key": dict(model, description="example outfit")}},
            ]:
                yield character, profile, date(2025, 1, 2)

    with patch.object(event_db_manager, "date", Day):
        for character, cfg, day in prompts():
            Day.selected = day
            yield ["prompt", character, cfg, str(day)], llm_manager.build_system_prompt(character, cfg)
    for responses in (True, False):
        text = "测试 [smile]"
        yield ["emotion", text, responses], emotion_tool.emotion_tool_request("fixture", text, responses)
    for text in ["", "日文 かな ё", "Hello, 世界! 🐈️ いろは. A_B 01234?", "👋🏾", "\r\n\t",
                 "<think>reason</think>visible", "leak</analysis>visible<think a='y'>private",
                 "<THINKING>1\n2</thinking>yes", "<Reasoning>test</reasoning>message", "ㅁㄴ한글",
                 "z" * 1023, "🐕🐩🐈", "🤔，、！？", "你好。\n" * 32]:
        yield ["text", text], token_usage.estimate_text_tokens(text)
        yield ["thinking", text, "reason"], list(llm_thinking.split_thinking_text(text, "reason"))
    for usage in [{}, {"prompt_tokens": "11", "completion_tokens": 4, "estimated": True},
                  {"input_tokens": -7, "output_tokens": 3.1}, {"total_tokens": 5}, None]:
        yield ["usage", usage], token_usage.normalize_token_usage(usage)
    for content in [
        "Hello",
        [{"type": "text", "text": "test"}, {"type": "image_url", "image_url": {"url": "data:test"}}],
        [{"type": "input_image", "image_url": "data:test"}],
        {"age": 4, "active": True, "name": "李明"},
    ]:
        messages = [{"role": "user", "content": content},
                    {"role": "assistant", "tool_calls": [{"name": "example", "arguments": "{}"}]},
                    {"role": "tool", "tool_call_id": "id", "content": "ok"}]
        yield ["value", content], token_usage.estimate_value_tokens(content)
        yield ["messages", messages], token_usage.estimate_messages_tokens(messages)
    # The new reader visits pages newest-first and keeps bounded history.
    # Compare both pagination boundaries and unlimited context to the old
    # forward prefix sums, including malformed and already tracked replies.
    history = [
        {
            "role": "assistant" if i % 3 else "user",
            "content": "こんにちは 🐈" if i % 5 else [{"type": "input_image", "image_url": "data:test"}],
            "reasoning_content": "fixture" if i % 7 else "",
            "tool_trace_json": ['{"llm_usage":{"total_tokens":17}}', "null", "[]", "bad", ""][i % 5],
        }
        for i in range(257)
    ]
    for n in (0, 1, 2, 127, 128, 129, 257):
        for limit in (0, 2, 12, 40, 100):
            expected = token_usage.estimate_untracked_history_usage(history[:n], input_overhead=17, history_limit=limit)
            yield ["untracked", history[:n], 17, limit], expected
    yield ["memory_system"], relationship_memory.MEMORY_EXTRACTOR_SYSTEM_PROMPT
    for config in [
        {}, {"user_name": " Alice "}, {"user_name": " Bob ", "pov_mode": "role", "pov_role_character": " a "},
        {"active_user_profile": "a", "user_profiles": [{"key": "b"}], "user_name": " Alice "},
        {"active_user_profile": "a", "user_profiles": [{"key": "b"}, {"key": " a "}]},
    ]:
        yield ["user_key", config], relationship_memory.user_key_from_config(config)
    db = Mock()
    for language in sorted((baseline / "lang").glob("*.json")):
        i18n_manager.set_language(language.stem)
        for index, affection in enumerate([0, 25, 40, 55, 70, 85]):
            name = "" if index == 0 else "Alice"
            snapshot = {
                "state": {"affection": affection, "trust": 31, "familiarity": 65, "mood_intensity": 24,
                          "mood": ["calm", "happy", "excited", "shy", "surprised", "tired"][index]},
                "global_memories": [{"kind": "profile", "content": "synthetic preference"}] if index % 2 else [],
                "memories": [{"kind": "note", "content": "synthetic memory"}] if index > 1 else [],
            }
            db.get_relationship_context.return_value = snapshot
            expected = relationship_memory.build_relationship_context(db, "a", name)
            yield ["relationship", snapshot, language.stem, name], expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=0, help="Also time the native operations")
    options = parser.parse_args()
    root = options.baseline.resolve(strict=True)
    fixtures = list(cases(root))
    requests = [c for c, _ in fixtures]
    if options.samples:
        requests.append(["bench", options.samples])
    raw = "\n".join(json.dumps(case, ensure_ascii=False) for case in requests)
    result = subprocess.run([str(options.probe.resolve(strict=True)), str(root)], input=raw.encode(),
                            stdout=subprocess.PIPE, cwd=root, timeout=180, check=True)
    lines = result.stdout.splitlines()
    if len(lines) != len(requests):
        raise RuntimeError(f"Expected {len(requests)} results, got {len(lines)}")
    errors = []
    for index, ((case, expected), line) in enumerate(zip(fixtures, lines)):
        actual = json.loads(line)
        if actual != expected:
            # Report offsets, never the prompt or private input to a provider.
            offset = next((i for i, (a, b) in enumerate(zip(str(actual), str(expected))) if a != b), None)
            errors.append((index, case[0], offset, len(str(expected)), len(str(actual))))
    report = {"cases": Counter(c[0] for c, _ in fixtures), "mismatches": errors}
    if options.samples:
        report["native"] = json.loads(lines[-1])
    print(json.dumps(report, indent=2))
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
