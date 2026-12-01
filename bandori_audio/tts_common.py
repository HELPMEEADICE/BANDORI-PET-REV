import json
import logging
import re

from bandori_core.action_bus import publish_lip_sync


_ACTION_TAG_RE = re.compile(r"\[(?:DONE|[A-Za-z0-9_.\-]+)\]")
_PARTIAL_ACTION_TAG_RE = re.compile(r"\[[A-Za-z0-9_.\-]*$")
_SOURCE_KEYS = ("web_search_sources", "search_sources", "sources")
_SOURCE_HEADER_RE = re.compile(r'\{\s*"(?:web_search_sources|search_sources|sources)"\s*:\s*\[')
_PARTIAL_SOURCE_HEADER_RE = re.compile(r'\{\s*(?:"([a-z_]*)"?\s*(?::\s*)?)?$')
_JSON_DECODER = json.JSONDecoder()


def strip_tts_action_tags(text: str) -> str:
    return _ACTION_TAG_RE.sub("", str(text or "")).strip()


def clean_tts_payload(text: str, strip_search_sources: bool = False) -> str:
    text = str(text or "")
    if strip_search_sources:
        text = re.sub(r"\{\s*\"(?:web_search_sources|search_sources|sources)\"\s*:\s*\[.*", "", text, flags=re.DOTALL)
    return strip_tts_action_tags(text).strip()


def should_stream_tts_input(config) -> bool:
    language = config.get("tts_language", "Chinese") or "Chinese"
    needs_translation = config.get("tts_translate_to_selected_language", True) and language not in {"Chinese", "zh", "中文"}
    return bool(config.get("tts_streaming", True) and not needs_translation)


class TTSStreamText:
    def __init__(self):
        self._tail = ""
        self._sources = ""

    def append(self, text: str) -> str:
        text = self._tail + self._strip_sources(self._sources + text)
        self._tail = ""
        text = _ACTION_TAG_RE.sub("", text)
        partial_tag = _PARTIAL_ACTION_TAG_RE.search(text)
        if partial_tag:
            self._tail = text[partial_tag.start():]
            text = text[:partial_tag.start()]
        return text

    def _strip_sources(self, text: str) -> str:
        self._sources = ""
        parts = []
        while header := _SOURCE_HEADER_RE.search(text):
            parts.append(text[:header.start()])
            try:
                _, end = _JSON_DECODER.raw_decode(text, header.start())
            except ValueError:
                self._sources = text[header.start():]
                return "".join(parts)
            text = text[end:]
        partial = _PARTIAL_SOURCE_HEADER_RE.search(text)
        if partial and any(key.startswith(partial[1] or "") for key in _SOURCE_KEYS):
            self._sources = text[partial.start():]
            text = text[:partial.start()]
        parts.append(text)
        return "".join(parts)


class SingleShotTTSCallbacksMixin:
    def _on_tts_audio_ready(self, sequence: int, generation: int, audio: bytes, media_type: str):
        del sequence
        if generation != self._tts_generation or self.sender() is not self._tts_worker:
            return
        if self._tts_worker is not None and self._tts_player is not None:
            self._tts_worker.prepare_lip_sync(self._tts_player)
            self._tts_player.enqueue(audio, media_type)

    def _on_tts_error(self, error_msg: str):
        logging.getLogger(type(self).__module__).warning("TTS error: %s", error_msg)

    def _on_tts_worker_finished(self):
        if self.sender() is self._tts_worker:
            self._tts_worker = None
            if self._tts_player is not None and self._tts_player.is_idle():
                self._on_tts_playback_finished()

    def _on_tts_mouth_pose_changed(self, level: float, form: float):
        if self._tts_playing_character:
            publish_lip_sync(self._tts_playing_character, level, form)

    def _on_tts_playback_finished(self):
        if self._tts_playing_character:
            publish_lip_sync(self._tts_playing_character, 0.0)
        if self._tts_worker is None:
            self._tts_playing_character = ""
