import asyncio
import json
import re
import struct
import threading
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from bandori_llm.llm_api_compat import (
    chat_completions_api_url,
    openai_compat_headers,
    sanitize_chat_body_for_url,
)
from bandori_llm.llm_thinking import split_thinking_text
from bandori_core.process_utils import app_base_dir
from bandori_audio.tts_common import strip_tts_action_tags
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE, SAMPLE_RATE, QwenTTSService, TTSInput, decode_pcm_delta


_DIALOG_GROUPS_KEY = "__groups"


def is_tts_enabled(tts_available: bool, config_manager) -> bool:
    return bool(tts_available and config_manager and config_manager.get("tts_enabled", False))
_REQUESTS_MODULE = None
_streaming_unavailable_urls: set[str] = set()


def _streaming_failure_is_incompatible(status_code) -> bool:
    return status_code in {400, 404, 405, 406, 415, 422, 501}


def _requests():
    global _REQUESTS_MODULE
    if _REQUESTS_MODULE is None:
        import requests as module
        _REQUESTS_MODULE = module
    return _REQUESTS_MODULE


CHARACTER_TRILINGUAL_NAMES = {
    "户山香澄":   ("戸山香澄 (Toyama Kasumi)",    "Kasumi Toyama"),
    "花园多惠":    ("花園たえ (Hanazono Tae)",      "Tae Hanazono"),
    "牛込里美":    ("牛込りみ (Ushigome Rimi)",      "Rimi Ushigome"),
    "山吹沙绫":    ("山吹沙綾 (Yamabuki Saaya)",    "Saaya Yamabuki"),
    "市谷有咲":    ("市ヶ谷有咲 (Ichigaya Arisa)",   "Arisa Ichigaya"),
    "美竹兰":     ("美竹蘭 (Mitake Ran)",         "Ran Mitake"),
    "青叶摩卡":    ("青葉モカ (Aoba Moca)",        "Moca Aoba"),
    "上原绯玛丽":   ("上原ひまり (Uehara Himari)",    "Himari Uehara"),
    "宇田川巴":    ("宇田川巴 (Udagawa Tomoe)",     "Tomoe Udagawa"),
    "羽泽鸫":     ("羽沢つぐみ (Hazawa Tsugumi)",    "Tsugumi Hazawa"),
    "丸山彩":     ("丸山彩 (Maruyama Aya)",       "Aya Maruyama"),
    "冰川日菜":    ("氷川日菜 (Hikawa Hina)",       "Hina Hikawa"),
    "白鹭千圣":    ("白鷺千聖 (Shirasagi Chisato)",  "Chisato Shirasagi"),
    "大和麻弥":    ("大和麻弥 (Yamato Maya)",       "Maya Yamato"),
    "若宫伊芙":    ("若宮イヴ (Wakamiya Eve)",      "Eve Wakamiya"),
    "弦卷心":     ("弦巻こころ (Tsurumaki Kokoro)",  "Kokoro Tsurumaki"),
    "濑田薰":     ("瀬田薫 (Seta Kaoru)",         "Kaoru Seta"),
    "北泽育美":    ("北沢はぐみ (Kitazawa Hagumi)",  "Hagumi Kitazawa"),
    "松原花音":    ("松原花音 (Matsubara Kanon)",    "Kanon Matsubara"),
    "奥泽美咲":    ("奥沢美咲 (Okusawa Misaki)",     "Misaki Okusawa (Michelle)"),
    "凑友希那":    ("湊友希那 (Minato Yukina)",      "Yukina Minato"),
    "冰川纱夜":    ("氷川紗夜 (Hikawa Sayo)",       "Sayo Hikawa"),
    "今井莉莎":    ("今井リサ (Imai Lisa)",         "Lisa Imai"),
    "宇田川亚子":   ("宇田川あこ (Udagawa Ako)",     "Ako Udagawa"),
    "白金燐子":    ("白金燐子 (Shirokane Rinko)",    "Rinko Shirokane"),
    "鳰原令王那":   ("鳰原令王那 / レイヤ (Nihara Reona / PAREO)", "Reona Nihara (PAREO)"),
    "佐藤益木":    ("佐藤ますき (Satou Masuki / MASKING)", "Masuki Satou (MASKING)"),
    "和奏瑞依":    ("和奏レイ (Wakana Rei / LAYER)", "Rei Wakana (LAYER)"),
    "朝日六花":    ("朝日六花 (Asahi Rokka / LOCK)",  "Rokka Asahi (LOCK)"),
    "珠手知由":    ("珠手ちゆ (Shude Chiyu / CHU²)",  "Chiyu Shude (CHU²)"),
    "仓田真白":    ("倉田ましろ (Kurata Mashiro)",     "Mashiro Kurata"),
    "桐谷透子":    ("桐ヶ谷透子 (Kirigaya Touko)",    "Touko Kirigaya"),
    "广町七深":    ("広町七深 (Hiromachi Nanami)",     "Nanami Hiromachi"),
    "二叶筑紫":    ("二葉つくし (Futaba Tsukushi)",     "Tsukushi Futaba"),
    "八潮瑠唯":    ("八潮瑠唯 (Yashio Rui)",         "Rui Yashio"),
    "高松灯":     ("高松燈 (Takamatsu Tomori)",     "Tomori Takamatsu"),
    "千早爱音":    ("千早愛音 (Chihaya Anon)",      "Anon Chihaya"),
    "要乐奈":     ("要楽奈 (Kaname Rāna)",        "Rāna Kaname"),
    "长崎素世":    ("長崎そよ (Nagasaki Soyo)",      "Soyo Nagasaki"),
    "椎名立希":    ("椎名立希 (Shiina Taki)",        "Taki Shiina"),
    "丰川祥子":    ("豊川祥子 (Togawa Sakiko)",     "Sakiko Togawa"),
    "若叶睦":     ("若葉睦 (Wakaba Mutsumi)",      "Mutsumi Wakaba"),
    "三角初华":    ("三角初華 (Misumi Uika)",       "Uika Misumi"),
    "八幡海铃":    ("八幡海鈴 (Yahata Umiri)",       "Umiri Yahata"),
    "祐天寺若麦":   ("祐天寺にゃむ (Yūtenji Nyamu)",  "Nyamu Yūtenji"),
    "仲町阿拉蕾": ("仲町 あられ (Arale Nakamachi)", "Arale Nakamachi"),
    "宫永野乃花": ("宮永 ののか (Nonoka Miyanaga)", "Nonoka Miyanaga"),
    "峰月律": ("峰月 律 (Ritsu Minetsuki)", "Ritsu Minetsuki"),
    "藤都子": ("藤 都子 (Miyako Fuji)", "Miyako Fuji"),
    "千石由乃": ("千石 ユノ (Yuno Sengoku)", "Yuno Sengoku"),
    "汐见萤": ("汐見 蛍 (Hotaru Shiomi)", "Hotaru Shiomi"),
    "伊泽枣": ("伊沢 なつめ (Natsume Izawa)", "Natsume Izawa"),
    "琴平凪": ("琴平 凪 (Nagi Kotohira)", "Nagi Kotohira"),
    "滨崎茉幌": ("浜崎 まほろ (Mahoro Hamasaki)", "Mahoro Hamasaki"),
    "和泉朋花": ("和泉 朋花 (Hōka Izumi)", "Hōka Izumi"),
    "须贺蕾叶": ("須賀 蕾叶 (Raika Suga)", "Raika Suga"),
    "马桥心玖": ("馬橋 心玖 (Miku Mahashi)", "Miku Mahashi"),
    "矢仓蓬咲": ("矢倉 蓬咲 (Yomogi Yakura)", "Yomogi Yakura"),
    "梅里千樱梨": ("梅里 ちえり (Chieri Umezato)", "Chieri Umezato"),
    "四宫宁月": ("四宮 寧月 (Shizuku Shinomiya)", "Shizuku Shinomiya"),
    "纯田真奈":    ("純田まな (Sumida Mana)",       "Mana Sumida"),
    "户山明日香":   ("戸山明日香 (Toyama Asuka)",    "Asuka Toyama"),
    "泽海奏多": ("沢海奏多 (Sawami Kanata)", "Kanata Sawami"),
    "薇欧拉": ("ビオラ (Viola)", "Viola"),
}


_ONE_CHAR_SURNAMES = frozenset({"凑", "要", "藤"})


def _find_referenced_characters(text: str) -> dict:
    if not text:
        return {}
    matched: dict[str, tuple[str, str]] = {}
    for cn, (jp, en_) in CHARACTER_TRILINGUAL_NAMES.items():
        if cn in text:
            matched[cn] = (jp, en_)
            continue
        for slen in (3, 2, 1):
            if slen >= len(cn):
                continue
            surname = cn[:slen]
            given = cn[slen:]
            if slen == 1 and surname not in _ONE_CHAR_SURNAMES:
                continue
            if surname in text:
                matched[cn] = (jp, en_)
                break
            if len(given) >= 2 and given in text:
                matched[cn] = (jp, en_)
                break
    return matched


def _build_translation_system_prompt(target_language_name: str, text: str = "") -> str:
    referenced = _find_referenced_characters(text)
    if referenced:
        appendix = "\n\n### BanG Dream! Character Name Reference (CN | JP | EN)\n"
        appendix += "\n".join(
            f"  {cn}  |  {jp}  |  {en_}"
            for cn, (jp, en_) in referenced.items()
        )
        return (
            f"把用户给出的中文聊天台词翻译成自然{target_language_name}，只输出译文，不要解释。保留语气，不要输出动作标签。"
            f"翻译人物名称时请参照以下对照表，按目标语言使用对应名称：\n{appendix}"
        )
    return f"把用户给出的中文聊天台词翻译成自然{target_language_name}，只输出译文，不要解释。保留语气，不要输出动作标签。"


def flush_tts_sentence(buffer: str) -> str:
    return buffer.strip()


def _aux_model_enable_thinking(config: dict):
    value = config.get("llm_aux_enable_thinking", None)
    return value if value in (True, False, None) else None


def _language_name(language: str) -> str:
    names = {
        "Japanese": "日语",
        "ja": "日语",
        "日文": "日语",
        "English": "英语",
        "en": "英语",
        "英文": "英语",
    }
    return names.get(language, language)


def _translate_to_selected_language(config: dict, text: str, target_language: str, worker=None) -> str:
    api_url = str(config.get("llm_aux_api_url", "") or "").strip() or str(config.get("llm_api_url", "") or "").strip()
    api_key = str(config.get("llm_aux_api_key", "") or "").strip() or str(config.get("llm_api_key", "") or "").strip()
    model_id = str(config.get("llm_aux_model_id", "") or "").strip() or str(config.get("llm_model_id", "") or "").strip()
    if not api_url or not api_key or not model_id:
        return ""
    body = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": _build_translation_system_prompt(_language_name(target_language), text)},
            {"role": "user", "content": text},
        ],
        "stream": False,
    }
    enable_thinking = _aux_model_enable_thinking(config)
    if enable_thinking is not None:
        body["enable_thinking"] = enable_thinking
        body["thinking"] = {"type": "enabled" if enable_thinking else "disabled"}
    request_url = chat_completions_api_url(api_url)
    sanitize_chat_body_for_url(body, request_url)
    req = urllib.request.Request(
        request_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=openai_compat_headers(api_key),
        method="POST",
    )
    if worker is not None and worker._cancelled.is_set():
        return ""
    resp = urllib.request.urlopen(req, timeout=60)
    if worker is not None and not worker._track_response(resp):
        return ""
    try:
        with resp:
            data = json.loads(resp.read().decode("utf-8"))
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
    translated, _reasoning = split_thinking_text(
        message.get("content", ""),
        reasoning,
    )
    return strip_tts_action_tags(translated)


class _CancelableTTSWorker(QThread):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancelled = threading.Event()
        self._io_lock = threading.Lock()
        self._active_response = None
        self._active_session = None

    def cancel(self):
        self._cancelled.set()
        self.requestInterruption()
        with self._io_lock:
            response = self._active_response
            session = self._active_session
        for resource in (response, session):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass

    def _track_response(self, response) -> bool:
        with self._io_lock:
            if self._cancelled.is_set():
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
        with self._io_lock:
            if self._active_response is response:
                self._active_response = None

    def _set_session(self, session):
        with self._io_lock:
            self._active_session = session

    def _release_session(self, session):
        with self._io_lock:
            if self._active_session is session:
                self._active_session = None

    def _should_translate(self, text_language: str) -> bool:
        if not self._config.get("tts_translate_to_selected_language", True):
            return False
        return text_language not in {"Chinese", "zh", "中文"}

    def _translate_text(self, text, language):
        translated = _translate_to_selected_language(self._config, text, language, self)
        if not translated and self._config.get("tts_preset") == "irodori":
            raise ValueError("Irodori requires Japanese translation. Check the LLM configuration.")
        return translated or text


class TTSTranslationWorker(_CancelableTTSWorker):
    translated = Signal(int, int, str, str)
    error = Signal(str)

    def __init__(self, sequence: int, generation: int, text: str, character: str, config: dict, parent=None):
        super().__init__(parent)
        self.sequence = sequence
        self.generation = generation
        self._text = text
        self._character = character
        self._config = config

    def run(self):
        try:
            selected_language = self._config.get("tts_language", "Chinese") or "Chinese"
            text = strip_tts_action_tags(self._text)
            if not text:
                return
            if self._should_translate(selected_language):
                text = self._translate_text(text, selected_language)
            if not self._cancelled.is_set():
                self.translated.emit(self.sequence, self.generation, text, self._character)
        except Exception as exc:
            if self._cancelled.is_set():
                return
            self.error.emit(f"TTS translation: {exc}")
            if self._config.get("tts_preset") == "irodori":
                return
            text = strip_tts_action_tags(self._text)
            if text:
                self.translated.emit(self.sequence, self.generation, text, self._character)

class TTSRequestWorker(_CancelableTTSWorker):
    audio_ready = Signal(int, int, bytes, str, object)
    error = Signal(str)

    def __init__(self, sequence: int, generation: int, text: str | TTSInput, character: str, config: dict, parent=None):
        super().__init__(parent)
        self.sequence = sequence
        self.generation = generation
        self._text_input = text if isinstance(text, TTSInput) else None
        self._text = text if isinstance(text, str) else ""
        self._character = character
        self._config = config
        self.prepared_text = ""
        self.prepared_language = ""
        self._lip_sync_text = ""
        self._realtime_task = None
        self._audio_emitted = False

    def cancel(self):
        self._cancelled.set()
        if self._text_input is not None:
            self._text_input.finish()
        with self._io_lock:
            if self._realtime_task is not None:
                loop, task = self._realtime_task
                loop.call_soon_threadsafe(task.cancel)
        super().cancel()

    def run(self):
        if self._cancelled.is_set():
            return
        session = None
        response = None
        try:
            selected_language = self._config.get("tts_language", "Chinese") or "Chinese"
            text_language = selected_language
            self.prepared_language = text_language
            session = _requests().Session()
            self._set_session(session)
            tts_url = self._tts_url()
            irodori = self._config.get("tts_preset") == "irodori"
            service = None if irodori else QwenTTSService.probe(session, tts_url, self._reference_character())
            if self._text_input is not None:
                if (not self._cancelled.is_set() and service is not None and service.continuous
                        and self._config.get("tts_streaming", True)
                        and not self._should_translate(selected_language)):
                    try:
                        asyncio.run(self._run_realtime(service, text_language))
                        if self._audio_emitted or self._cancelled.is_set():
                            return
                    except Exception as exc:
                        if self._audio_emitted:
                            if not self._cancelled.is_set():
                                self.error.emit(f"TTS: {exc}")
                            return
                self._text = self._text_input.wait_for_text()
                if self._cancelled.is_set():
                    return
                self._config = {**self._config, "tts_speed_rate": self._text_input.speed_rate}
            text = strip_tts_action_tags(self._text)
            if not text:
                return
            if self._should_translate(selected_language):
                try:
                    text = self._translate_text(text, selected_language)
                except Exception as exc:
                    if self._cancelled.is_set():
                        return
                    self.error.emit(f"TTS translation: {exc}")
                    if irodori:
                        return
            self.prepared_text = text
            if self._cancelled.is_set():
                return
            if service is not None:
                self._run_qwen_http(session, service, text, text_language)
                return

            payload = {
                "refer_wav_path": self._reference_audio_path(),
                "text": text,
                "text_language": text_language,
                "cut_punc": "",
            }
            try:
                payload["temperature"] = max(0.01, min(2.0, float(self._config.get("tts_temperature", 0.9))))
            except (TypeError, ValueError):
                payload["temperature"] = 0.9
            if self._config.get("tts_use_reference_text", False):
                prompt_text = self._reference_prompt_text(selected_language)
                if prompt_text:
                    payload["prompt_text"] = prompt_text
            if irodori:
                emotion = self._config.get("emotion_text")
                if isinstance(emotion, str) and emotion.strip():
                    payload["emotion_text"] = emotion.strip()
            else:
                self._apply_qwen_lora(payload)
            speed_applied = self._apply_speed_factor(payload)

            try_streaming = (
                bool(self._config.get("tts_streaming", not irodori))
                and tts_url not in _streaming_unavailable_urls
            )
            streaming = try_streaming
            cache_streaming_rejection = False
            last_error = ""
            while True:
                payload["stream_mode"] = "normal" if streaming else "close"
                if streaming:
                    payload["media_type"] = "ogg"
                    payload["stream_format"] = "framed"
                    payload["chunk_size"] = 8
                else:
                    payload["media_type"] = "wav"
                    payload.pop("stream_format", None)
                    payload.pop("chunk_size", None)

                try:
                    if self._cancelled.is_set():
                        return
                    response = session.post(tts_url, json=payload, stream=streaming, timeout=120)
                    if not self._track_response(response):
                        session.close()
                        self._release_session(session)
                        return
                    if response.status_code != 200 and speed_applied:
                        try:
                            response.close()
                        except Exception:
                            pass
                        self._release_response(response)
                        payload.pop("speed_factor", None)
                        response = session.post(tts_url, json=payload, stream=streaming, timeout=120)
                        if not self._track_response(response):
                            session.close()
                            self._release_session(session)
                            return
                    if response.status_code != 200:
                        last_error = f"TTS HTTP {response.status_code}: {response.text[:240]}"
                        if streaming:
                            if _streaming_failure_is_incompatible(response.status_code):
                                cache_streaming_rejection = True
                            self._release_response(response)
                            response.close()
                            response = None
                            streaming = False
                            continue
                        break
                    last_error = ""
                    if not streaming and cache_streaming_rejection:
                        _streaming_unavailable_urls.add(tts_url)
                    if streaming:
                        content_type = response.headers.get("Content-Type", "")
                        if "application/octet-stream" in content_type:
                            self._read_framed_stream(response)
                        else:
                            for chunk in response.iter_content(chunk_size=None):
                                if self._cancelled.is_set():
                                    response.close()
                                    return
                                if chunk:
                                    self._emit_audio(chunk, "ogg")
                    elif response.content and not self._cancelled.is_set():
                        self._emit_audio(response.content, "wav")
                    return
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")
                    last_error = f"TTS HTTP {exc.code}: {body[:240]}"
                except Exception as exc:
                    last_error = f"TTS: {exc}"
                if response is not None:
                    self._release_response(response)
                    try:
                        response.close()
                    except Exception:
                        pass
                    response = None
                if streaming and not self._audio_emitted:
                    streaming = False
                    continue
                break
            if last_error and not self._cancelled.is_set():
                self.error.emit(last_error)
                return
        except urllib.error.HTTPError as exc:
            if self._cancelled.is_set():
                return
            body = exc.read().decode("utf-8", errors="replace")
            self.error.emit(f"TTS HTTP {exc.code}: {body[:240]}")
        except Exception as exc:
            if not self._cancelled.is_set():
                self.error.emit(f"TTS: {exc}")
        finally:
            if response is not None:
                self._release_response(response)
                try:
                    response.close()
                except Exception:
                    pass
            if session is not None:
                self._release_session(session)
                try:
                    session.close()
                except Exception:
                    pass

    async def _run_realtime(self, service: QwenTTSService, language: str):
        with self._io_lock:
            if self._cancelled.is_set():
                return
            self._realtime_task = (asyncio.get_running_loop(), asyncio.current_task())
        try:
            await service.stream(self._text_input, language, self._append_prepared_text, self._emit_qwen_pcm)
        except asyncio.CancelledError:
            if not self._cancelled.is_set():
                raise
        finally:
            with self._io_lock:
                self._realtime_task = None

    def _append_prepared_text(self, text: str):
        self.prepared_text += text

    def _take_lip_sync_update(self) -> tuple[str, str, bool] | None:
        text = self.prepared_text
        if text == self._lip_sync_text:
            return None
        append = bool(self._lip_sync_text and text.startswith(self._lip_sync_text))
        delta = text[len(self._lip_sync_text):] if append else text
        self._lip_sync_text = text
        return delta, self.prepared_language, append

    def _emit_audio(self, audio: bytes, media_type: str = "wav"):
        if audio and not self._cancelled.is_set():
            self._audio_emitted = True
            self.audio_ready.emit(self.sequence, self.generation, audio, media_type, self._take_lip_sync_update())

    def _emit_qwen_pcm(self, pcm: bytes):
        self._emit_audio(pcm, QWEN_PCM_MEDIA_TYPE)

    def _run_qwen_http(self, session, service: QwenTTSService, text: str, language: str):
        settings = {"model": service.model, "voice": service.voice, "language_type": language, "text": text}
        if self._config.get("tts_streaming", True):
            try:
                if self._request_qwen_http(session, service, settings, streaming=True):
                    return
            except Exception:
                if self._audio_emitted or self._cancelled.is_set():
                    raise
        if not self._cancelled.is_set():
            self._request_qwen_http(session, service, settings, streaming=False)

    def _request_qwen_http(self, session, service: QwenTTSService, settings: dict, *, streaming: bool) -> bool:
        url = service.base_url + "v1/audio/speech"
        with session.post(url, json={**settings, "stream": streaming}, stream=streaming, timeout=120) as response:
            if not self._track_response(response):
                return True
            try:
                response.raise_for_status()
                if streaming:
                    for line in response.iter_lines(chunk_size=None):
                        if self._cancelled.is_set():
                            return True
                        if line:
                            delta = json.loads(line)["output"]["audio"].get("data")
                            if delta:
                                self._emit_qwen_pcm(decode_pcm_delta(delta))
                    return self._audio_emitted
                audio_id = response.json()["output"]["audio"]["id"]
            finally:
                self._release_response(response)
        if self._cancelled.is_set():
            return True
        with session.get(service.audio_url(audio_id), timeout=120, stream=True) as response:
            if self._track_response(response):
                try:
                    response.raise_for_status()
                    self._emit_audio(response.content)
                finally:
                    self._release_response(response)
        return self._audio_emitted

    def _read_framed_stream(self, response):
        buffer = bytearray()
        expected_size = None
        for chunk in response.iter_content(chunk_size=65536):
            if self._cancelled.is_set():
                response.close()
                return
            if not chunk:
                continue
            buffer.extend(chunk)
            while True:
                if expected_size is None:
                    if len(buffer) < 4:
                        break
                    expected_size = struct.unpack(">I", buffer[:4])[0]
                    del buffer[:4]
                if len(buffer) < expected_size:
                    break
                audio = bytes(buffer[:expected_size])
                del buffer[:expected_size]
                expected_size = None
                self._emit_audio(audio, "ogg")

    def _tts_url(self) -> str:
        url = str(self._config.get("tts_api_url", "") or "").strip() or "http://127.0.0.1:9880/"
        return url if url.endswith("/") else url + "/"

    def _reference_dir(self):
        from bandori_models.collections_data import resource_dir
        return resource_dir(app_base_dir(), self._reference_character(), "audio_reference")

    def _reference_character(self) -> str:
        return str(self._config.get("tts_reference_character", "") or "").strip() or self._character

    def _reference_audio_path(self) -> str:
        ref_char = self._reference_character()
        ref_dir = self._reference_dir()
        for suffix in (".mp3", ".wav", ".flac", ".ogg", ".m4a"):
            path = ref_dir / f"{ref_char}{suffix}"
            if path.exists():
                return str(path)
        return str(ref_dir / f"{ref_char}.mp3")

    def _reference_prompt_text(self, text_language: str) -> str:
        if text_language not in {"Japanese", "ja", "日文"}:
            return ""
        ref_char = self._reference_character()
        path = self._reference_dir() / "dialog.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return ""
        value = data.get(ref_char, "")
        return value if isinstance(value, str) else ""

    def _apply_qwen_lora(self, payload: dict):
        loras = self._available_qwen_loras()
        if loras is None:
            return
        lora_id = self._reference_lora_id()
        if lora_id and lora_id in loras:
            payload["lora_id"] = lora_id
            return
        self._unload_qwen_lora()

    def _available_qwen_loras(self) -> dict | None:
        try:
            response = _requests().get(self._tts_url() + "lora/list", timeout=5)
            if response.status_code != 200:
                return None
            loras = response.json().get("loras")
            return loras if isinstance(loras, dict) else None
        except Exception:
            return None

    def _unload_qwen_lora(self):
        try:
            _requests().post(self._tts_url() + "lora/unload", timeout=5)
        except Exception:
            pass

    def _apply_speed_factor(self, payload: dict) -> bool:
        try:
            speed = float(self._config.get("tts_speed_rate", 1.0))
        except (TypeError, ValueError):
            speed = 1.0
        speed = max(0.75, min(1.25, speed))
        if abs(speed - 1.0) < 0.015:
            return False
        payload["speed_factor"] = round(speed, 3)
        return True

    def _reference_lora_id(self) -> str:
        path = self._reference_dir() / "dialog.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return ""
        groups = data.get(_DIALOG_GROUPS_KEY, {})
        if not isinstance(groups, dict):
            return ""
        ref_char = self._reference_character()
        for group in groups.values():
            if not isinstance(group, dict):
                continue
            members = group.get("characters", [])
            if ref_char in members:
                return str(group.get("lora_id", "") or "").strip()
        return ""

class TTSPlaybackUnavailable(RuntimeError):
    """The native playback extension could not be loaded."""


class TTSPlayer(QObject):
    error = Signal(str)
    level_changed = Signal(float)
    mouth_pose_changed = Signal(float, float)
    playback_finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        try:
            from bandori_core._pet_audio import NativeOutput, prepare_playback
        except ImportError as exc:
            raise TTSPlaybackUnavailable("Rust TTS playback is required. Run: python tools/build_audio.py") from exc
        self._playback = NativeOutput()
        self._prepare_playback = prepare_playback
        self._lip_target = ""
        self._level_timer = QTimer(self)
        self._level_timer.setInterval(33)
        self._level_timer.timeout.connect(self._emit_level)

    def stop(self):
        self._playback.reset()
        self._level_timer.stop()
        if self._lip_target:
            self._lip_target = ""
            return
        self.level_changed.emit(0.0)
        self.mouth_pose_changed.emit(0.0, 0.0)

    def finish_input(self):
        if self._lip_target:
            self._playback.finish_input()

    def enqueue(self, audio: bytes, media_type: str = "wav", lip_sync: tuple[str, str, bool] | None = None,
                *, character: str = ""):
        if not audio:
            return
        try:
            pcm_rate = SAMPLE_RATE if media_type == QWEN_PCM_MEDIA_TYPE else None
            packet = self._prepare_playback(audio, pcm_rate)
        except Exception as exc:
            self.error.emit(f"TTS audio decode failed: {exc}")
            return
        if packet is None:
            return

        layout = self._playback.layout()
        changed_target = self._lip_target != character and (self._lip_target or self._level_timer.isActive())
        if changed_target or (layout is not None and layout != packet.layout):
            self.stop()
        try:
            if character and self._lip_target != character:
                from bandori_core.ipc_bus import ipc_inbound_queue_key
                from bandori_core.mapped_memory import queue_file_path
                from bandori_core.shared_memory_ipc import make_peer_id
                self._playback.bind_lips(queue_file_path(ipc_inbound_queue_key()), make_peer_id("oneshot"), character)
                self._lip_target = character
            queued = self._playback.enqueue(packet, lip_sync)
        except Exception as exc:
            if self._lip_target:
                self.stop()
            self.error.emit(f"TTS playback failed: {exc}")
            return
        # Preview players retain their public Qt meter and completion signals.
        # Bound reminder players advance and reset their own mouth in Rust.
        if queued and not self._lip_target and not self._level_timer.isActive():
            self._level_timer.start()

    def is_idle(self) -> bool:
        return self._playback.is_idle()

    def _emit_level(self):
        try:
            level, mouth_open, mouth_form, finished = self._playback.tick()
        except Exception as exc:
            self.stop()
            self.error.emit(f"TTS playback failed: {exc}")
            return
        if finished:
            self._level_timer.stop()
        self.level_changed.emit(level)
        self.mouth_pose_changed.emit(mouth_open, mouth_form)
        if finished:
            self.playback_finished.emit()
