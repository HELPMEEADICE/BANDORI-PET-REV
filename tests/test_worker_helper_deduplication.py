from types import SimpleNamespace

import pytest

from bandori_audio.tts_manager import _CancelableTTSWorker, TTSRequestWorker, TTSTranslationWorker
from tests.native_llm import Turn, chat_call, chat_frame, sse


@pytest.mark.parametrize("configured,expected", [(1, 1), ("bad", 5), (None, 5), (99, 20)])
def test_continue_limit_is_shared_by_stream_turns(configured, expected):
    rounds = [sse(chat_call("continue_conversation", content=str(i), call_id="")) for i in range(expected - 1)]
    turn = Turn(*rounds, sse(chat_frame("last")), llm_auto_continue_enabled=True,
                llm_auto_continue_max_turns=configured)
    assert turn.last["content"] == "last" and len(turn.messages) == expected
    for i, request in enumerate(turn.bodies):
        names = [t["function"]["name"] for t in request["tools"]]
        assert ("continue_conversation" in names) == (i + 1 < expected)


def test_no_unrequested_prefetch_or_auto_continuation():
    turn = Turn(sse(chat_frame("done")), text="latest news")
    assert len(turn.requests) == 1
    names = {tool["function"]["name"] for tool in turn.bodies[0]["tools"]}
    assert "web_search" not in names and "continue_conversation" not in names


def test_tts_workers_inherit_one_translation_decision():
    enabled = SimpleNamespace(_config={"tts_translate_to_selected_language": True})
    disabled = SimpleNamespace(_config={"tts_translate_to_selected_language": False})

    assert _CancelableTTSWorker._should_translate(enabled, "Japanese")
    assert not _CancelableTTSWorker._should_translate(enabled, "Chinese")
    assert not _CancelableTTSWorker._should_translate(disabled, "Japanese")
    assert "_should_translate" not in TTSTranslationWorker.__dict__
    assert "_should_translate" not in TTSRequestWorker.__dict__
