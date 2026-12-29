"""Selection state and bounded asynchronous work for the model detail panel."""

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QPixmap

from bandori_core.i18n_manager import tr as _tr
from bandori_models.collections_data import is_revue
from bandori_services.network_worker import delete_thread_when_stopped
from settings_window.images import read_scaled_image
from settings_window.workers import ModelDetailImageWorker, ModelDetailMetadataWorker


_DETAIL_IMAGE_PIXMAP_CACHE_LIMIT = 8


def merge_model_entry(previous: dict, entry: dict) -> dict:
    """Keep placement and extension fields, but only carry actions across identical outfits."""
    preserve_keys = (
        "window_x", "window_y", "window_width", "window_height",
        "pixel_window_x", "pixel_window_y", "pixel_window_placement", "pet_mode",
    )
    if previous.get("character") == entry["character"] and previous.get("costume") == entry["costume"]:
        preserve_keys += (
            "default_motion", "default_expression", "click_motion_profile_name", "click_motion_actions",
        )
    merged = {**previous, **entry}
    merged.update((key, previous[key]) for key in preserve_keys if key in previous)
    return merged


class ModelDetailMixin:
    def _init_model_detail_loads(self):
        self._detail_image_pixmap_cache = {}
        self._pending_model_detail_image = None
        self._model_detail_image_worker = None
        self._model_detail_image_request_id = 0
        self._model_detail_metadata_worker = None
        self._model_detail_metadata_request_id = 0
        self._pending_model_detail_metadata_item = None
        self._model_detail_metadata_timer = QTimer(self)
        self._model_detail_metadata_timer.setSingleShot(True)
        self._model_detail_metadata_timer.timeout.connect(self._flush_queued_model_detail_metadata_load)

    def _cancel_model_detail_loads(self):
        # A queued signal may outlive requestInterruption(), even when the
        # selection returns to the very same character and outfit.
        self._model_detail_image_request_id += 1
        self._model_detail_metadata_request_id += 1
        self._pending_model_detail_image = None
        self._pending_model_detail_metadata_item = None
        self._model_detail_metadata_timer.stop()
        for worker in (self._model_detail_image_worker, self._model_detail_metadata_worker):
            if worker is not None:
                worker.requestInterruption()

    def _invalidate_model_resources(self):
        self._cancel_model_detail_loads()
        self._detail_image_pixmap_cache.clear()
        if self._model_detail_widget.isVisible():
            self._show_model_detail()

    def _show_model_detail(self):
        item = self._selected_model_item()
        if not item:
            self._enter_model_selection()
            return
        self._selecting_model = False
        self._set_character_tools_visible(False)
        self._clear_selection_cards()
        self._selection_scroll.hide()
        self._selection_grid_widget.hide()
        self._selection_back_btn.hide()
        self._selection_title.setText(_tr("SettingsWindow.model_detail_title"))
        self._selection_subtitle.setText(_tr("SettingsWindow.model_detail_subtitle"))
        self._model_detail_widget.show()

        character = item["character"]
        costume = item["costume"]
        self._current_char = character
        self._current_costume = costume
        self._selected_costume = costume
        self._selected_band = self._model_manager.get_character_band(character)

        display = self._model_manager.get_display_name(character)
        costume_name = self._model_manager.get_costume_display_name(character, costume)
        band_name = self._model_manager.get_band_display_name(self._selected_band) if self._selected_band else ""
        get_model_format = getattr(self._model_manager, "get_model_format", None)
        model_format = item.get("format") or (get_model_format(character, costume) if get_model_format else "")
        if hasattr(self, "_detail_format_badge"):
            self._detail_format_badge.setText("VRM" if str(model_format).lower() == "vrm" else "MOC3")
            self._detail_format_badge.setVisible(str(model_format or "").lower() in {"moc3", "vrm"})
            self._detail_format_badge.raise_()
        self._detail_name.setText(display)
        self._detail_costume.setText(_tr("SettingsWindow.detail_costume", costume=costume_name))
        if band_name and not is_revue(character):
            band_name = _tr("SettingsWindow.detail_band", band=band_name)
        self._detail_band.setText(band_name)
        self._set_model_detail_metadata_loading()
        self._queue_model_detail_metadata_load(item)

        self._portrait_retry_available = True
        self._queue_model_detail_image_load(character)

    def _load_detail_character_pixmap(self, character: str):
        cache = getattr(self, "_detail_image_pixmap_cache", None)
        if cache is None:
            cache = {}
            self._detail_image_pixmap_cache = cache
        if character in cache:
            pixmap = cache.pop(character)
            cache[character] = pixmap
            return pixmap

        pixmap = QPixmap.fromImage(read_scaled_image(
            self._model_manager.get_character_image_path(character),
            self._model_manager.get_character_image_data(character),
            self._detail_image_decode_size(),
        ))
        result = pixmap if not pixmap.isNull() else None
        self._cache_detail_character_pixmap(character, result)
        return result

    def _detail_image_decode_size(self):
        label = getattr(self, "_detail_image", None)
        if label is None:
            return QSize(400, 260)
        size = label.size()
        dpr = self.devicePixelRatioF()
        return QSize(round(size.width() * dpr), round(size.height() * dpr))

    def _cache_detail_character_pixmap(self, character: str, pixmap):
        cache = self._detail_image_pixmap_cache
        cache.pop(character, None)
        if pixmap is None:
            # A transient read/decode failure must be retried on next selection.
            return
        cache[character] = pixmap
        while len(cache) > _DETAIL_IMAGE_PIXMAP_CACHE_LIMIT:
            cache.pop(next(iter(cache)))

    def _queue_model_detail_image_load(self, character: str):
        if not self._model_detail_widget.isVisible():
            # Construction prepares the selected model, but the first Show
            # starts its image request once the native window is ready.
            return
        self._model_detail_image_request_id += 1
        self._pending_model_detail_image = None
        previous_worker = self._model_detail_image_worker
        if previous_worker is not None:
            previous_worker.requestInterruption()

        cache = getattr(self, "_detail_image_pixmap_cache", {})
        if character in cache:
            pixmap = cache.pop(character)
            cache[character] = pixmap
            self._show_model_detail_pixmap(character, pixmap)
            return

        self._detail_image.hide()
        self._detail_image.clear()
        if previous_worker is not None:
            self._pending_model_detail_image = character
            return
        worker = ModelDetailImageWorker(
            self._model_manager, character, parent=self,
            image_size=self._detail_image_decode_size(),
        )
        self._model_detail_image_worker = worker
        worker.request_id = self._model_detail_image_request_id
        worker.image_loaded.connect(self._on_model_detail_image_loaded)
        worker.finished.connect(self._on_model_detail_worker_completed)
        worker.start()

    def _refresh_visible_model_detail_image(self):
        if not self._model_detail_widget.isVisible():
            return
        item = self._selected_model_item()
        if not item:
            return
        character = item["character"]
        if self._model_detail_image_worker is None and self._detail_image.pixmap().isNull():
            self._queue_model_detail_image_load(character)

    def _on_model_detail_image_loaded(self, result: dict):
        worker = self.sender()
        if (worker is None or worker is not self._model_detail_image_worker
                or worker.request_id != self._model_detail_image_request_id):
            return
        request_id = worker.request_id
        character = str(result.get("character", "") or "")
        item = self._selected_model_item()
        if not item or item.get("character") != character:
            return

        pixmap = QPixmap.fromImage(result["image"])
        pixmap = pixmap if not pixmap.isNull() else None
        if pixmap is None and self._portrait_retry_available:
            self._portrait_retry_available = False
            QTimer.singleShot(180, self, lambda: self._refresh_visible_model_detail_image()
                              if request_id == self._model_detail_image_request_id else None)
            return
        self._cache_detail_character_pixmap(character, pixmap)
        self._show_model_detail_pixmap(character, pixmap)

    def _on_model_detail_worker_completed(self, worker=None):
        if worker is None:
            worker = self.sender()
        for attr in ("_model_detail_image_worker", "_model_detail_metadata_worker"):
            if getattr(self, attr, None) is worker:
                setattr(self, attr, None)
        self._retired_settings_workers = [
            item for item in self._retired_settings_workers if item is not worker
        ]
        delete_thread_when_stopped(worker)
        # At most one worker and the latest pending request per resource.
        # Native archive reads cannot necessarily stop until the call returns.
        if self._model_detail_image_worker is None and getattr(self, "_pending_model_detail_image", None):
            self._queue_model_detail_image_load(self._pending_model_detail_image)
        if (self._model_detail_metadata_worker is None
                and getattr(self, "_pending_model_detail_metadata_item", None)
                and not self._model_detail_metadata_timer.isActive()):
            self._flush_queued_model_detail_metadata_load()

    def _show_model_detail_pixmap(self, character: str, pixmap):
        item = self._selected_model_item()
        if not item or item.get("character") != character:
            return
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(
                self._detail_image_decode_size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(self.devicePixelRatioF())
            self._detail_image.setPixmap(scaled)
        else:
            self._detail_image.setText(self._model_manager.get_display_name(character))
        self._reveal_detail_portrait()

    def _reveal_detail_portrait(self):
        # Decode and entrance can finish in either order. Show the populated
        # child once, so its first paint invalidates the card at full opacity.
        if not self._model_detail_widget.isVisible() or self.windowOpacity() < 1.0:
            return
        if self._detail_image.pixmap().isNull() and not self._detail_image.text():
            return
        self._detail_image.show()

    def _set_model_detail_metadata_loading(self):
        loading_text = _tr("SettingsWindow.loading", default="加载中...")
        for combo in (
            self._default_motion_combo,
            self._default_expression_combo,
            self._click_motion_profile_combo,
            *self._click_motion_combos.values(),
            *self._click_expression_combos.values(),
        ):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(loading_text, userData="")
            combo.setCurrentIndex(0)
            combo.blockSignals(False)
        if hasattr(self, "_click_motion_profile_name"):
            self._click_motion_profile_name.clear()

    def _queue_model_detail_metadata_load(self, item: dict):
        self._model_detail_metadata_request_id += 1
        worker = getattr(self, "_model_detail_metadata_worker", None)
        if worker is not None:
            worker.requestInterruption()
        self._pending_model_detail_metadata_item = dict(item)
        timer = getattr(self, "_model_detail_metadata_timer", None)
        if timer is not None:
            timer.start(120)

    def _flush_queued_model_detail_metadata_load(self):
        item = getattr(self, "_pending_model_detail_metadata_item", None)
        if not item or getattr(self, "_model_detail_metadata_worker", None) is not None:
            return
        self._pending_model_detail_metadata_item = None
        self._start_model_detail_metadata_load(item)

    def _start_model_detail_metadata_load(self, item: dict):
        if not self._model_detail_widget.isVisible():
            # A configuration import can refresh the selection behind another
            # page. Showing the detail page will queue the current item again.
            return
        custom_profiles = self._cfg.get_click_motion_profiles() if self._cfg else []
        worker = ModelDetailMetadataWorker(
            self._model_manager,
            item,
            custom_profiles,
            parent=self,
        )
        self._model_detail_metadata_worker = worker
        worker.request_id = self._model_detail_metadata_request_id
        worker.metadata_loaded.connect(self._on_model_detail_metadata_loaded)
        worker.error.connect(self._on_model_detail_metadata_failed)
        worker.finished.connect(self._on_model_detail_worker_completed)
        worker.start()

    def _is_current_detail_metadata(self, worker) -> bool:
        return (worker is not None and worker is self._model_detail_metadata_worker
                and worker.request_id == self._model_detail_metadata_request_id)

    def _on_model_detail_metadata_loaded(self, metadata: dict):
        if not self._is_current_detail_metadata(self.sender()):
            return
        item = self._selected_model_item()
        if not item:
            return
        if item.get("character") != metadata.get("character") or item.get("costume") != metadata.get("costume"):
            return
        motions = metadata["motions"]
        expressions = metadata["expressions"]
        item["click_motion_actions"] = metadata.get("click_motion_actions", {})
        self._populate_default_motion_combo_with_names(item, motions)
        self._populate_default_expression_combo_with_names(item, expressions)
        self._populate_click_motion_combos_with_names(item, motions, expressions)
        self._reload_click_motion_profiles(
            select_name=str(metadata.get("click_motion_profile_name", "") or "")
        )

    def _on_model_detail_metadata_failed(self, error: str):
        if not self._is_current_detail_metadata(self.sender()):
            return
        print(f"Failed to load model detail metadata: {error}")

    def _selected_model_item(self):
        for item in self._configured_models:
            if item["character"] == self._selected_list_character:
                return item
        return None
