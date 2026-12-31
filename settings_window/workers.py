import ssl
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtCore import QObject, SIGNAL
from PySide6.QtGui import QImage

from settings_window.constants import *
from bandori_models.collections_data import is_revue, model_package_path
from bandori_live2d.click_motion_presets import (
    BUILTIN_PROFILE_NAMES,
    builtin_click_motion_profiles,
)
from settings_window.images import read_scaled_image
from settings_window.model_actions import profile_actions, read_action_names
from bandori_llm import native
from bandori_llm.llm_api_compat import openai_compat_headers
from bandori_services.network_worker import CancelableNetworkWorker


def start_settings_worker(window, worker):
    """Retain a job even when its result slot has cleared the active reference."""
    if isinstance(worker, QThread):
        # Several workers expose finished(payload). Select the actual QThread
        # signal, which fires after run() returns on success, failure or cancel.
        QObject.connect(worker, SIGNAL("finished()"), window._on_settings_thread_stopped)
        window._settings_threads.add(worker)
    worker.start()


class UpdateCheckWorker(QThread):
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._runtime = getattr(parent, "_runtime_client", None)

    def run(self):
        try:
            from bandori_core.app_update import UpdateInfo, check_for_updates, detect_update_channel

            if self._runtime is not None and getattr(sys, "frozen", False):
                value = self._runtime.worker_call("update.check", {"channel": detect_update_channel()},
                                                  self.isInterruptionRequested, timeout=50)
                if value is not None and not self.isInterruptionRequested():
                    self.finished.emit(UpdateInfo(**value))
                return
            self.finished.emit(check_for_updates())
        except Exception as exc:
            self.error.emit(str(exc))


class UpdateApplyWorker(QThread):
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, update_info, parent=None):
        super().__init__(parent)
        self._update_info = update_info

    def run(self):
        try:
            from bandori_core.app_update import apply_update

            self.finished.emit(apply_update(self._update_info))
        except Exception as exc:
            self.error.emit(str(exc))


class McpConnectionTestWorker(CancelableNetworkWorker):
    finished = Signal(str)
    error = Signal(str)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self._config = dict(config or {})

    def run(self):
        try:
            from bandori_tools.mcp_bridge import test_mcp_servers

            self._config["_cancel_event"] = self.cancel_event
            success, details = test_mcp_servers(self._config)
            if self.cancelled():
                return
            if success:
                self.finished.emit(details)
            else:
                self.error.emit(details)
        except Exception as exc:
            if not self.cancelled():
                self.error.emit(str(exc))


class ModelPackageDownloadWorker(QThread):
    progress = Signal(dict)
    finished = Signal(dict)
    error = Signal(str)

    def __init__(self, package_keys: list[str], models_dir, parent=None, overwrite: bool = False):
        super().__init__(parent)
        self._package_keys = list(package_keys)
        self._models_dir = models_dir
        self._overwrite = bool(overwrite)
        self._downloaded_bytes = 0
        self._total_bytes = 0
        self._known_sizes: dict[str, int] = {}
        self._done = 0
        self._total = len(self._package_keys)
        self._started_at = 0.0
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._active_responses = set()

    def requestInterruption(self):
        self._cancel_event.set()
        with self._lock:
            responses = list(self._active_responses)
        for response in responses:
            try:
                response.close()
            except Exception:
                pass
        super().requestInterruption()

    def _cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @staticmethod
    def _remove_partial_file(part) -> None:
        try:
            part.unlink(missing_ok=True)
        except OSError as exc:
            print(f"Failed to remove partial model download {part}: {exc}", file=sys.stderr)

    def run(self):
        if not self._package_keys:
            self.finished.emit({"downloaded": 0, "failed": []})
            return
        self._started_at = time.monotonic()
        downloaded = 0
        failed = []
        try:
            # Keep the QThread alive until the pool has released all responses
            # and partial files, including after cancellation or a submit error.
            with ThreadPoolExecutor(max_workers=min(8, self._total)) as executor:
                futures = {
                    executor.submit(self._download_one, key): key for key in self._package_keys
                }
                for future in as_completed(futures):
                    if self._cancelled():
                        for pending in futures:
                            pending.cancel()
                        return
                    package_key = futures[future]
                    try:
                        if future.result() == "downloaded":
                            downloaded += 1
                    except Exception as exc:
                        failed.append(f"{package_key}: {exc}")
                    with self._lock:
                        self._done += 1
                    self._emit_progress(package_key)
        except Exception as exc:
            if not self._cancelled():
                self.error.emit(str(exc))
            return
        if self._cancelled():
            return
        self.finished.emit({"downloaded": downloaded, "failed": failed})

    def _download_one(self, package_key: str):
        target = model_package_path(self._models_dir, package_key)
        filename = urllib.parse.quote(target.name, safe="")
        if is_revue(package_key):
            url = f"{REVUE_PACKAGE_BASE_URL}/{filename}?view=false"
        else:
            url = f"{MODEL_PACKAGE_BASE_URL}/{filename}"
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_suffix(".zst.part")
        if self._cancelled():
            self._remove_partial_file(part)
            return "cancelled"
        self._remove_partial_file(part)
        if not self._overwrite and target.exists() and target.stat().st_size > 0:
            return "skipped"
        req = urllib.request.Request(url, headers={"User-Agent": "Bandori-Pet/1.0"}, method="GET")
        ctx = ssl.create_default_context()
        installed = False
        try:
            with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
                with self._lock:
                    self._active_responses.add(resp)
                if self._cancelled():
                    return "cancelled"
                length = int(resp.headers.get("Content-Length") or 0)
                if length:
                    with self._lock:
                        self._known_sizes[package_key] = length
                        self._total_bytes = sum(self._known_sizes.values())
                    self._emit_progress(package_key)
                with part.open("wb") as file:
                    while True:
                        if self._cancelled():
                            return "cancelled"
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        if self._cancelled():
                            return "cancelled"
                        file.write(chunk)
                        with self._lock:
                            self._downloaded_bytes += len(chunk)
                        self._emit_progress(package_key)
            if self._cancelled():
                return "cancelled"
            downloaded_size = part.stat().st_size
            if downloaded_size <= 0:
                raise RuntimeError("empty response")
            if length > 0 and downloaded_size != length:
                raise RuntimeError(
                    f"incomplete response: expected {length} bytes, got {downloaded_size}"
                )
            with part.open("rb") as package:
                if package.read(4) != bytes.fromhex("28 b5 2f fd"):
                    raise RuntimeError(f"Invalid Zstandard package: {filename}")
            part.replace(target)
            installed = True
            return "downloaded"
        finally:
            with self._lock:
                self._active_responses.discard(locals().get("resp"))
            if not installed:
                self._remove_partial_file(part)

    def _emit_progress(self, current: str):
        if self._cancelled():
            return
        elapsed = max(time.monotonic() - self._started_at, 0.001)
        with self._lock:
            downloaded_bytes = self._downloaded_bytes
            total_bytes = self._total_bytes
            done = self._done
            known_count = len(self._known_sizes)
        self.progress.emit({
            "downloaded_bytes": downloaded_bytes,
            "total_bytes": total_bytes,
            "known_count": known_count,
            "done": done,
            "total": self._total,
            "speed": downloaded_bytes / elapsed,
            "current": current,
        })


class ModelDetailImageWorker(QThread):
    image_loaded = Signal(dict)

    def __init__(self, model_manager, character: str, parent=None, image_size=None):
        super().__init__(parent)
        self._model_manager = model_manager
        self._character = str(character or "")
        self._image_size = image_size or QSize(400, 260)

    def run(self):
        try:
            path = self._model_manager.get_character_image_path(self._character)
            if self.isInterruptionRequested():
                return
            data = self._model_manager.get_character_image_data(self._character)
            if self.isInterruptionRequested():
                return
            image = read_scaled_image(path, data, self._image_size)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            # Deliver a failed read through the same retry path as a bad PNG.
            print(f"Failed to load portrait for {self._character}: {exc}", file=sys.stderr)
            image = QImage()
        if self.isInterruptionRequested():
            return
        self.image_loaded.emit({
            "character": self._character,
            "image": image,
        })


class ModelDetailMetadataWorker(QThread):
    metadata_loaded = Signal(dict)
    error = Signal(str)

    def __init__(self, model_manager, item: dict, custom_profiles: list[dict] | None = None, parent=None):
        super().__init__(parent)
        self._model_manager = model_manager
        self._item = dict(item or {})
        self._custom_profiles = [dict(profile) for profile in (custom_profiles or [])]

    def run(self):
        try:
            character = self._item.get("character", "")
            costume = self._item.get("costume", "")
            motions, expressions = read_action_names(
                self._model_manager, self._item, cancelled=self.isInterruptionRequested,
            )
            if self.isInterruptionRequested():
                return
            actions = normalize_click_motion_actions(
                self._item.get("click_motion_actions", {}),
                motions,
                expressions,
            )
            profile_name = self._matching_click_motion_profile_name(
                motions,
                expressions,
                actions,
            )
            if self.isInterruptionRequested():
                return
            self.metadata_loaded.emit({
                "character": character,
                "costume": costume,
                "motions": motions,
                "expressions": expressions,
                "click_motion_actions": actions,
                "click_motion_profile_name": profile_name,
            })
        except Exception as exc:
            self.error.emit(str(exc))

    def _profile_actions(self, name: str, motions: list[str], expressions: list[str]) -> dict | None:
        return profile_actions(name, self._item["character"], motions, expressions, self._custom_profiles)

    def _profile_matches(self, name: str, motions: list[str], expressions: list[str], actions: dict) -> bool:
        profile_actions = self._profile_actions(name, motions, expressions)
        return profile_actions is not None and profile_actions == actions

    def _matching_click_motion_profile_name(self, motions: list[str], expressions: list[str], actions: dict) -> str:
        stored_name = str(self._item.get("click_motion_profile_name", "") or "").strip()
        if stored_name:
            if stored_name in BUILTIN_PROFILE_NAMES:
                return stored_name
            if self._profile_matches(stored_name, motions, expressions, actions):
                return stored_name

        for preset in builtin_click_motion_profiles():
            name = preset.get("name", "")
            if name and self._profile_matches(name, motions, expressions, actions):
                return name

        for profile in self._custom_profiles:
            name = str(profile.get("name", "") or "").strip()
            if name and name not in BUILTIN_PROFILE_NAMES and self._profile_matches(name, motions, expressions, actions):
                return name
        return ""


class TestConnectionWorker(CancelableNetworkWorker):
    succeeded = Signal()
    error = Signal(str)

    def __init__(self, api_url: str, api_key: str, model_id: str, api_mode: str = "chat_completions", parent=None):
        super().__init__(parent)
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key
        self._model_id = model_id
        self._api_mode = api_mode
        self._runtime = getattr(parent, "_runtime_client", None)

    def run(self):
        try:
            if self._runtime is not None:
                self._runtime.worker_call("llm.test_connection", {
                    "api_url": self._api_url, "api_key": self._api_key, "model_id": self._model_id,
                    "api_mode": self._api_mode,
                }, self.cancelled)
                if not self.cancelled():
                    self.succeeded.emit()
                return
            headers = openai_compat_headers(self._api_key)

            try:
                if self._api_mode == "responses" and not is_google_generative_language_url(self._api_url):
                    self._test_responses_request(headers)
                else:
                    self._test_chat_completions_request(headers)
                if not self.cancelled():
                    self.succeeded.emit()
            except urllib.error.HTTPError as e:
                if self._api_mode == "responses" and e.code in (400, 403, 404, 422):
                    self._test_chat_completions_request(headers)
                    if not self.cancelled():
                        self.succeeded.emit()
                    return
                raise
        except urllib.error.HTTPError as e:
            try:
                err_body = json.loads(e.read().decode("utf-8"))
                msg = err_body.get("error", {}).get("message", str(e))
            except Exception:
                msg = str(e)
            if not self.cancelled():
                self.error.emit(f"HTTP {e.code}: {msg}")
        except urllib.error.URLError as e:
            if not self.cancelled():
                self.error.emit(f"Network error: {e.reason}")
        except Exception as e:
            if not self.cancelled():
                self.error.emit(str(e))

    def _test_responses_request(self, headers: dict):
        url = responses_api_url(self._api_url)
        body = {
            "model": self._model_id,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hi"}]}],
        }
        data = native.request_json(self, native.Request(url, headers, body), 30)
        if data is None:
            return
        if not data.get("id"):
            raise ValueError("Unexpected response format")

    def _test_chat_completions_request(self, headers: dict):
        url = chat_completions_api_url(self._api_url)
        body = {
            "model": self._model_id,
            "messages": [{"role": "user", "content": "Hi"}],
        }
        sanitize_chat_body_for_url(body, url)

        data = native.request_json(self, native.Request(url, headers, body), 30)
        if data is None:
            return
        if not data.get("choices", []):
            raise ValueError("Unexpected response format")


class FetchModelsWorker(CancelableNetworkWorker):
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, models_url: str, api_key: str, parent=None):
        super().__init__(parent)
        self._models_url = models_url
        self._api_key = api_key
        self._runtime = getattr(parent, "_runtime_client", None)

    def run(self):
        try:
            if self._runtime is not None:
                result = self._runtime.worker_call("llm.list_models", {
                    "api_url": self._models_url, "api_key": self._api_key,
                }, self.cancelled)
                if not self.cancelled():
                    self.finished.emit(result)
                return
            headers = openai_compat_headers(
                self._api_key,
                include_content_type=False,
            )

            data = native.request_json(self, native.Request(self._models_url, headers), 30)
            if data is None:
                return
            models = data.get("data", [])
            if not isinstance(models, list):
                raise ValueError("Unexpected response format")
            ids = [m["id"] for m in models if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]
            if not self.cancelled():
                self.finished.emit(sorted(ids))
        except urllib.error.HTTPError as e:
            try:
                err_body = json.loads(e.read().decode("utf-8"))
                msg = err_body.get("error", {}).get("message", str(e))
            except Exception:
                msg = str(e)
            if not self.cancelled():
                self.error.emit(f"HTTP {e.code}: {msg}")
        except urllib.error.URLError as e:
            if not self.cancelled():
                self.error.emit(f"Network error: {e.reason}")
        except Exception as e:
            if not self.cancelled():
                self.error.emit(str(e))
