"""UI-side services for native pets. Lives in main.py's process, never in Rust.

Owns the Rust menu and chat process handles, plugin services, and persistence.
The native process owns all pet pixels, animation, input and window behavior.
"""
import json
import random
import uuid

from PySide6.QtCore import QObject, QRect, Signal
from PySide6.QtGui import QGuiApplication

from bandori_core import native_chat, native_radial
from bandori_core.process_utils import app_base_dir


def _compact_rect(pos):
    """Convert the initial native snapshot to the same logical units as Compact."""
    defaults = (100, 100, 400, 0)
    scale = pos.get("wayland_scale")
    origin = (0, 0)
    if not isinstance(scale, (int, float)) or scale <= 0:
        scale = pos.get("scale")
        output = pos.get("output_origin")
        if (isinstance(scale, (int, float)) and scale > 0
                and isinstance(output, (list, tuple)) and len(output) == 2
                and all(isinstance(n, int) for n in output)):
            origin = output
        else:
            scale = 1
    try:
        rect = []
        for key, default, offset in zip(("x", "y", "w", "h"), defaults, (*origin, 0, 0)):
            value = int(pos.get(key, default))
            value = offset + round((value - offset) / scale)
            # Match the native compact consumer and keep QRect arithmetic safe.
            rect.append(max(-1_000_000, min(value, 1_000_000)))
        return tuple(rect)
    except (TypeError, ValueError, OverflowError):
        return defaults


class NativePetServices(QObject):
    screen_conditions_changed = Signal()

    def __init__(self, app, config, manager, broadcast, open_settings, children, *, plugins=None, position_lookup=None):
        super().__init__(app)
        self._children = children
        self.cfg = config
        self.manager = manager
        self.broadcast = broadcast
        self.open_settings = open_settings
        self.roles = {}
        self._position_lookup = position_lookup
        self._overlays = {}
        self.rust_radial = native_radial.RadialRuntime(self, children)
        self.rust_radial.screens_changed.connect(self._refresh_overlay_screens)
        self._plugins = plugins
        self._radial_plugins = None
        self.rust_chat = native_chat.RustChatRuntime(self, children)
        self._plugin_bridge = None
        from bandori_audio.music_bounce import NativeMusicService
        self._music = NativeMusicService(self, self._music_source_changed)
        self._closed = False
        self._captures = {}
        self._outfit_workers = {}
        self._connect_plugins(app)

    def _connect_plugins(self, app):
        from plugin_system.bridge import PluginComponentBridge
        bridge = PluginComponentBridge("pet", app)
        self._plugin_bridge = bridge

        def target(payload):
            character = str((payload or {}).get("character", ""))
            return character or next(iter(self.roles), "")

        bridge.register_service("pet.info", lambda p: self._pet_info(target(p)), permission="pet.read")
        for service, command in (("pet.motion.play", "action"), ("pet.expression.set", "expression"),
                                 ("pet.position.set", "position"), ("pet.visibility.set", "visibility")):
            def control(payload, command=command):
                data = dict(payload or {})
                if command == "action":
                    self.broadcast("PREVIEW_MOTION\t{}\t{}\t{}".format(target(data), data.get("motion", ""), data.get("expression", "")))
                else:
                    self.control(target(data), command, **{k: v for k, v in data.items() if k != "character"})
                return {"ok": True}
            bridge.register_service(service, control, permission="pet.control")
        bridge.connect()

    def _position(self, char):
        """Look up coordinates only for a UI operation or a plugin request."""
        role = self.roles.get(char, {})
        instance = role.get("instance")
        if not instance or self._position_lookup is None:
            return role.get("position", {})
        raw = self._position_lookup(instance)
        if raw:
            try:
                pos = json.loads(raw)
            except (ValueError, TypeError):
                return {}
            if isinstance(pos, dict) and pos.get("instance") == instance and pos.get("character") == char:
                return pos
        return {}

    def _pet_info(self, char):
        role = self.roles.get(char)
        return dict(role, position=self._position(char)) if role else {}

    def configure_models(self, models):
        active = {model.get("character"): model for model in models}
        # launch_pet replaces every process, even when the costume name stays
        # the same. No menu click may cross the instance boundary.
        for char in self.roles:
            self.rust_radial.dismiss(char, drop=True)
        for char in set(self.roles) - set(active):
            self.roles.pop(char, None)
            overlay = self._overlays.pop(char, None)
            if overlay:
                overlay.close()
        for char, model in active.items():
            role = self.roles.setdefault(char, {"character": char})
            role.update(visible=False, pressed=False, instance="", position={})
            role["costume"] = model.get("costume", "")
            role["mode"] = model.get("pet_mode", "live2d")
            role["path"] = model.get("path", "")
        self._sync_music()
        self.screen_conditions_changed.emit()

    def screen_instance(self, char):
        role = self.roles.get(char, {})
        pos = role.get("position", {})
        if (role.get("visible") and role.get("instance") and pos.get("instance") == role["instance"]
                and all(isinstance(pos.get(k), (int, float)) and pos[k] > 0 for k in ("w", "h"))):
            return role["instance"]
        return None

    def screen_character(self, system):
        from bandori_core.reminder_core import default_reminder_character
        mode = self.cfg.get("screen_awareness_character_mode", "random_visible")
        if mode == "fixed":
            char = self.cfg.get("screen_awareness_character", "")
        elif mode == "default":
            char = default_reminder_character(self.cfg)
        else:
            candidates = ([m["character"] for m in self.cfg.get("models", []) if m.get("character")]
                          if system else [c for c in self.roles if self.screen_instance(c)])
            char = random.choice(candidates) if candidates else (default_reminder_character(self.cfg) if system else "")
        return char if (system and char in self.manager.characters) or self.screen_instance(char) else ""

    def system_target_valid(self, char):
        from bandori_core.reminder_core import default_reminder_character
        if char not in self.manager.characters:
            return False
        mode = self.cfg.get("screen_awareness_character_mode", "random_visible")
        if mode == "fixed":
            return char == self.cfg.get("screen_awareness_character")
        if mode == "default":
            return char == default_reminder_character(self.cfg)
        return any(m.get("character") == char for m in self.cfg.get("models", [])) or char == default_reminder_character(self.cfg)

    def screen_busy(self, char):
        return (any(r.get("pressed") for r in self.roles.values())
                or any(w.screen_busy(protect_draft=c == char) for c, w in self._overlays.items()))

    def conversation_left(self, user, char, conv):
        overlay = self._overlays.get(char)
        if overlay is not None:
            overlay.conversation_left((user, char, conv))

    def present_screen(self, ctx, text):
        char = ctx["character"]
        if not ctx["instance"] or self.screen_instance(char) != ctx["instance"]:
            return "target"
        overlay = self._ensure_overlay(char)
        if overlay is None:
            return "presentation_failed"
        return overlay.present_screen(ctx, text, lambda: self._position_overlay(char, overlay))

    def control(self, character, command, **data):
        data.update(character=character, command=command)
        self.broadcast("NATIVE_CONTROL\t" + json.dumps(data, ensure_ascii=False))

    def _reset_pet_positions(self):
        """Center the pets on the primary work area, offsetting overlapping roles."""
        screen = QGuiApplication.primaryScreen()
        for index, char in enumerate(self.roles):
            pos = self._position(char)
            width, height = pos.get("w"), pos.get("h")
            if not screen or not all(isinstance(v, int) and v > 0 for v in (width, height)):
                # Before the first geometry report the renderer can still recover
                # a window that is outside the monitor's work area.
                self.control(char, "reset")
                continue
            # PEER_POS and NATIVE_CONTROL use physical pixels. The Qt work area
            # and the 48 px spacing from the desktop layout are in logical units.
            scale = screen.devicePixelRatio()
            area = screen.availableGeometry()
            left, top = round(area.left() * scale), round(area.top() * scale)
            dx = max(0, round(area.width() * scale) - width)
            dy = max(0, round(area.height() * scale) - height)
            offset = round((index - (len(self.roles) - 1) / 2) * 48 * scale)
            x = left + max(0, min(dx, dx // 2 + offset))
            self.control(char, "position", x=x, y=top + dy // 2)

    def handle_event(self, event):
        if not isinstance(event, dict):
            return
        char = str(event.get("character", ""))
        if not char:
            return
        data = event.get("data", {})
        if not isinstance(data, dict):
            return
        role = self.roles.setdefault(char, {"character": char, "costume": event.get("costume", ""), "visible": False})
        if role.get("costume") and event.get("costume") != role["costume"]:
            return
        kind = event.get("event")
        if kind in ("ready", "mode") and data.get("pet_mode") in ("pixel", "live2d"):
            role["mode"] = data["pet_mode"]
        if kind == "ready":
            if role.get("instance") and role["instance"] != event.get("instance"):
                self.rust_radial.dismiss(char, drop=True)
            overlay = self._overlays.get(char)
            if role.get("instance") != event.get("instance") and overlay is not None:
                overlay.invalidate_screen_history()
            role.update(instance=event.get("instance", ""), visible=False, pressed=False, position={})
            # The position ring can overtake a reliable ready event. A second
            # positive geometry edge need not arrive until the next launch.
            role["position"] = self._position(char)
            if overlay is not None and role["position"] and overlay.instance != role["instance"]:
                self._position_overlay(char, overlay, pos=role["position"])
            self.screen_conditions_changed.emit()
            # A restarted pet attaches at the tail of the control queue.
            role.pop("music_active", None)
            self._sync_music()
            self._music_source_changed(self._music.path)
            if self.cfg.get("compact_ai_window_enabled", False) and not self.cfg.get("compact_ai_window_auto_hide", False):
                overlay = self._ensure_overlay(char)
                if overlay is not None:
                    overlay.show()
            self._request_outfit_description(char)
        elif kind == "presentation" and event.get("instance") and role.get("instance") in (None, "", event["instance"]):
            state = data.get("visible") is True, data.get("pressed") is True
            if role.get("instance") == event["instance"] and state == (role.get("visible"), role.get("pressed")):
                return
            role.update(instance=event["instance"], visible=state[0], pressed=state[1])
            if not role["visible"] and char in self._overlays:
                self._overlays[char].invalidate_screen_history()
            self.screen_conditions_changed.emit()
        elif kind == "music_active":
            role["music_active"] = bool(data.get("active", False))
            self._sync_music()
        elif kind == "hover":
            self._on_pet_hover(char, bool(data.get("inside", False)))
        elif kind == "snapshot":
            self._start_outfit_description(char, data.get("path", ""))
        elif kind == "placement":
            placement = dict(data)
            mode = placement.pop("pet_mode", None)
            role["placement"] = placement
            self._save_placement(char, event.get("costume", ""), placement, mode)
        elif kind == "context_menu" and (not role.get("instance") or event.get("instance") == role["instance"]):
            self.show_menu(char, data)
        elif kind == "clicked" and self._plugin_bridge:
            self._plugin_bridge.notify_event("pet.clicked", {"character": char, **data})
        elif kind == "error":
            print("Neocari: " + str(data.get("message", "unknown backend error")))

    def handle_line(self, line):
        command, _, raw = line.partition("\t")
        if command == "OPEN_CHAT":
            char = raw or next(iter(self.roles), "")
            if char:
                self.open_chat(char)
            return
        if command not in {"PEER_POS", "PEER_OFFLINE", "AI_EVENT", "CHAT_EVENT", "REMINDER_EVENT", "POKE_USER", "SETTINGS"}:
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if command == "SETTINGS" and isinstance(data, list):
            data = {key: self.cfg.get(key) for key in data if isinstance(key, str)}
        if not isinstance(data, dict):
            return
        if command == "SETTINGS":
            if "drag_locked" in data:
                self.rust_radial.sync_locked(data["drag_locked"])
            self._sync_music(data)
            from bandori_core.relationship_memory import user_key_from_config
            self.rust_chat.sync_settings()
            user_key = user_key_from_config(self.cfg)
            for overlay in self._overlays.values():
                overlay.settings_changed(data, user_key)
            if "compact_ai_window_enabled" in data:
                auto_hide = self.cfg.get("compact_ai_window_auto_hide", False)
                for char in self.roles:
                    overlay = self._overlays.get(char)
                    if data["compact_ai_window_enabled"] and not auto_hide:
                        overlay = self._ensure_overlay(char)
                    if overlay is not None:
                        overlay.apply_compact_setting(data["compact_ai_window_enabled"])
            if data.get("reset_pet_positions") is True:
                self._reset_pet_positions()
            if data.get("compact_ai_window_reset_position", False):
                for char, overlay in self._overlays.items():
                    overlay.reset_position_offset()
                    self._position_overlay(char, overlay)
            return
        char = str(data.get("character") or data.get("target_character") or "")
        if command == "PEER_OFFLINE":
            self.rust_radial.dismiss(char, drop=True)
            self.roles.pop(char, None)
            self._sync_music()
            overlay = self._overlays.pop(char, None)
            if overlay:
                overlay.close()
            self.screen_conditions_changed.emit()
            return
        if command == "PEER_POS":
            role = self.roles.setdefault(char, {"character": char, "visible": False})
            if data.get("instance") and role.get("instance") != data["instance"]:
                return
            # Rust sends only geometry availability changes here. The compact
            # process follows movement directly on its native subscription.
            first = not role.get("position")
            was_ready = bool(self.screen_instance(char))
            role["position"] = data
            changed = bool(self.screen_instance(char)) != was_ready
            if changed:
                self.screen_conditions_changed.emit()
            overlay = self._overlays.get(char)
            if overlay is not None and (first or changed):
                self._position_overlay(char, overlay)
            return
        if not self.cfg.get("compact_ai_window_enabled", False):
            return
        enabled_key = {"AI_EVENT": "ai_event_overlay_enabled", "CHAT_EVENT": "chat_integration_overlay_enabled"}.get(command)
        if enabled_key and not self.cfg.get(enabled_key, True):
            return
        characters = [char] if char else list(self.roles)
        for char in characters:
            if char not in self.roles:
                continue
            overlay = self._ensure_overlay(char)
            if overlay is None:
                continue
            overlay.reveal()
            overlay.apply_ai_event(data)

    def _on_pet_hover(self, char, inside):
        reveal = bool(
            self.cfg.get("compact_ai_window_enabled", False)
            and self.cfg.get("compact_ai_window_auto_hide", False)
            and self.cfg.get("compact_ai_window_show_on_hover", True)
        )
        overlay = self._overlays.get(char)
        if overlay is None:
            if not (inside and reveal):
                return
            overlay = self._ensure_overlay(char)
            if overlay is None:
                return
        elif inside and not overlay.isVisible():
            self._position_overlay(char, overlay)
        overlay.set_pet_hovered(inside, reveal=reveal)

    def _ensure_overlay(self, char):
        overlay = self._overlays.get(char)
        if overlay is None:
            overlay = self.rust_chat.overlay(char)
            if overlay is None:
                return None
            self._overlays[char] = overlay
        # Streaming AI events can arrive much faster than screen changes.
        # A bound compact view already tracks its own native pet.
        if overlay.instance != self.roles.get(char, {}).get("instance", ""):
            self._position_overlay(char, overlay)
        return overlay

    def _refresh_overlay_screens(self):
        for char, overlay in self._overlays.items():
            self._position_overlay(char, overlay)

    def _position_overlay(self, char, overlay, *, pos=None):
        x, y, w, h = _compact_rect(self._position(char) if pos is None else pos)
        app = QGuiApplication.instance()
        screen = None
        if isinstance(app, QGuiApplication):
            screen = app.screenAt(QRect(x, y, w, h).center()) or app.primaryScreen()
        overlay.position(x, y, w, h, screen=screen)

    def _request_outfit_description(self, char):
        if not self.cfg.get("llm_live2d_outfit_recognition_enabled", False):
            return
        from bandori_models.outfit_description import model_fingerprint
        from bandori_models.outfit_description_config import outfit_description_key
        from bandori_core.process_utils import app_data_dir
        role = self.roles.get(char, {})
        if role.get("mode") == "pixel" or not role.get("path"):
            return
        costume = role.get("costume", "")
        fingerprint = model_fingerprint(role["path"])
        cached = self.cfg.get("outfit_descriptions", {}).get(outfit_description_key(char, costume), {})
        if cached.get("description") and cached.get("model_fingerprint") == fingerprint:
            return
        directory = app_data_dir() / ".cache" / "native-captures"
        directory.mkdir(parents=True, exist_ok=True)
        path = str(directory / (uuid.uuid4().hex + ".png"))
        self._captures[path] = (char, costume, fingerprint)
        self.control(char, "snapshot", path=path)

    def _start_outfit_description(self, char, path):
        import base64
        from pathlib import Path
        capture = self._captures.pop(path, None)
        if capture is None or capture[0] != char:
            return
        _, costume, fingerprint = capture
        try:
            image = "data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode("ascii")
        finally:
            Path(path).unlink(missing_ok=True)
        if self.roles.get(char, {}).get("costume") != costume:
            return
        from bandori_models.outfit_description import OutfitDescriptionWorker, make_outfit_description_entry
        from bandori_services.network_worker import delete_thread_when_stopped
        costume_name = self.manager.get_costume_display_name(char, costume)
        worker = OutfitDescriptionWorker(dict(getattr(self.cfg, "_data", {})), image,
            self.manager.get_display_name(char), costume, costume_name)
        key = (char, costume)
        self._outfit_workers[key] = worker

        def finished(description="", source=""):
            self._outfit_workers.pop(key, None)
            if description and not self._closed and self.roles.get(char, {}).get("costume") == costume:
                from bandori_core.ipc_bus import send_ipc_message
                entry = make_outfit_description_entry(char, costume, costume_name, description, fingerprint, source)
                send_ipc_message("OUTFIT_DESCRIPTION\t" + json.dumps(entry, ensure_ascii=False))
            delete_thread_when_stopped(worker)

        worker.finished.connect(finished)
        worker.error.connect(lambda _error: finished())
        worker.start()

    def _save_placement(self, char, costume, placement, mode=None):
        self.cfg.load()
        models = list(self.cfg.get("models", []))
        if not models and (char, costume) == (self.cfg.get("character"), self.cfg.get("costume")):
            prefix = "pixel_window_" if (mode or self.cfg.get("pet_mode")) == "pixel" else "window_"
            self.cfg.set(prefix + "placement", placement)
            for key in ("x", "y", "width", "height"):
                if key in placement:
                    self.cfg.set(prefix + key, placement[key])
            self.cfg.save()
            return
        for model in models:
            if model.get("character") == char and model.get("costume") == costume:
                # The previous mode can report a final position after SETTINGS commits.
                pixel = (mode or model.get("pet_mode")) == "pixel"
                model["pixel_window_placement" if pixel else "window_placement"] = placement
                for key in ("x", "y", "width", "height"):
                    prefix = "pixel_window_" if pixel else "window_"
                    model[prefix + key] = placement.get(key, model.get(prefix + key, 0))
                self.cfg.set("models", models)
                self.cfg.save()
                return

    def _chat_context(self, char, *, hook=False):
        pos = self._position(char)
        pet = []
        for key, default in (("x", 100), ("y", 100), ("w", 400), ("h", 500)):
            try:
                value = int(pos.get(key, default))
            except (TypeError, ValueError, OverflowError):
                value = default
            pet.append(value if -(2**31) <= value < 2**31 else default)
        return {"pet": pet, "group_characters": [c for c in self.roles if isinstance(c, str) and c], "hook": hook}

    def open_chat(self, char):
        if self._closed or self._children.shutting_down:
            return
        context = self._chat_context(char)
        x, y, w, h = context["pet"]
        args = [
            "--character", char, "--pet-x", str(x), "--pet-y", str(y), "--pet-w", str(w),
            "--pet-h", str(h), "--group-characters", json.dumps(context["group_characters"]),
            "--start-private-chat",
        ]
        self.rust_chat.open_chat(args, focus=char)

    def show_menu(self, char, position):
        if self._closed or self._children.shutting_down or char not in self.roles:
            return
        from bandori_core.i18n_manager import tr
        if self._plugins and self._radial_plugins is None:
            self._load_radial_plugins()
        items = []
        for action, glyph, color in (
            ("chat", "💬", [138, 43, 226]), ("costume", "👗", [220, 50, 120]),
            ("motion", "🎬", [30, 144, 255]), ("pixel", "2D", [124, 92, 210]),
        ):
            if action == "pixel" and self.roles.get(char, {}).get("mode") != "pixel" and not all(
                (app_base_dir() / "pixels" / name).is_file() for name in (char + ".webp", "frames.json")
            ):
                continue
            items.append({"action": action, "label": tr("PetWindow.radial_" + action), "glyph": glyph, "color": color, "enabled": True})
        self._show_payload(dict(position, character_id=char, items=items))

    def _load_radial_plugins(self):
        # Keep plugin code and permissions on the Python side. A separate
        # component transport preserves callback IDs for multi-target plugins.
        from plugin_system.bridge import PluginComponentBridge
        from plugin_system.native import NativePluginLoader

        self._radial_bridge = PluginComponentBridge("radial", self)
        self._radial_plugins = NativePluginLoader(
            "radial", paths=self._plugins.paths, transport_factory=self._radial_bridge.native_transport,
            application=self.parent(), controller=self._show_payload, safe_mode=self._plugins.safe_mode,
            objects={"show_payload": self._show_payload, "close_menu": self._close_menu},
        )
        self._radial_plugins.load_all()

    def _close_menu(self, character_id=None):
        if not character_id and len(self.roles) == 1:
            character_id = next(iter(self.roles))
        if character_id in self.roles:
            self.rust_radial.dismiss(character_id)

    def _show_payload(self, payload):
        char = payload.get("character_id")
        if not char and len(self.roles) == 1:
            char = next(iter(self.roles))
        if char not in self.roles:
            return
        items = []
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").strip()
            color = item.get("color") or [80, 80, 80]
            if not action or not isinstance(color, (tuple, list)) or len(color) != 3:
                continue
            try:
                rgb = [int(channel) for channel in color]
            except (TypeError, ValueError, OverflowError):
                continue
            if all(0 <= channel <= 255 for channel in rgb):
                items.append(dict(action=action, label=str(item.get("label") or ""), glyph=str(item.get("glyph") or ""),
                                  color=rgb, enabled=bool(item.get("enabled", True))))
        if self._plugins:
            for entry in self._plugins.contributions.list("ui", location="radial_menu"):
                spec = entry.get("spec", {})
                if not isinstance(spec, dict):
                    continue
                color = spec.get("color")
                if not (isinstance(color, list) and len(color) == 3
                        and all(type(c) is int and 0 <= c <= 255 for c in color)):
                    color = [91, 91, 116]
                items.append({
                    "action": f"plugin:{entry['plugin_id']}:{entry['id']}",
                    "label": str(spec.get("label", entry["id"]) or ""),
                    "glyph": str(spec.get("glyph", "") or ""),
                    "color": color, "enabled": bool(spec.get("enabled", True)),
                })
        if items:
            position = {key: payload[key] for key in ("x", "y", "coordinate_space", "screen_name", "screen_geometry")
                        if key in payload}
            if any(item["action"] == "chat" for item in items):
                hook = bool(self._plugins and self._plugins.events.subscriptions("radial.action.before"))
                position["chat"] = self._chat_context(char, hook=hook)
            self.rust_radial.show(char, dict(position, locked=bool(self.cfg.get("drag_locked", False)), items=items))

    def menu_action(self, char, action, session):
        if self._plugins:
            result = self._plugins.dispatch_event("radial.action.before", {"character": char, "action": action})
            child = self.rust_radial.child
            if result.get("cancelled") or not child or child.sessions.get(char) is not session:
                return
            action = str(result.get("payload", {}).get("action") or action)
        if self._closed or self._children.shutting_down or char not in self.roles:
            return
        if action == "chat":
            # Only approval or redirection from a plugin comes back through
            # ACT. The request owner in Rust performs the launch or focus.
            child = self.rust_radial.child
            if child and child.sessions.get(char) is session:
                child.post("CHAT", character_id=char, request_id=session.request_id, chat=self._chat_context(char))
        elif action == "costume":
            self.open_settings(f"OPEN_SETTINGS\tcostumes\t{char}")
        elif action == "motion":
            self.control(char, "motion")
        elif action == "pixel":
            self._toggle_pixel(char)
        elif action.startswith("plugin:") and self._plugins:
            self._plugins.notify_event("radial.action", {"character": char, "action": action})

    def menu_lock(self, locked):
        if self._closed or self._children.shutting_down:
            return
        patch = {"drag_locked": locked}
        if not self.cfg.save(patch=patch):
            self.rust_radial.sync_locked(self.cfg.get("drag_locked", False))
            return
        self.broadcast("SETTINGS\t" + json.dumps(patch))

    def _toggle_pixel(self, char):
        import copy
        self.cfg.load()
        models = copy.deepcopy(self.cfg.get("models", []))
        role = self.roles.get(char, {})
        if not models and char == self.cfg.get("character") and role.get("costume"):
            # A legacy single-role launch has no models[] entry yet.
            model = {"character": char, "costume": role["costume"], "path": role.get("path", ""),
                     "pet_mode": self.cfg.get("pet_mode", "live2d")}
            for prefix in ("window_", "pixel_window_"):
                for field in ("x", "y", "placement"):
                    key = prefix + field
                    model[key] = self.cfg.get(key, {} if field == "placement" else -1)
            models.append(model)
        for model in models:
            if model.get("character") == char:
                model["pet_mode"] = "live2d" if model.get("pet_mode") == "pixel" else "pixel"
                from bandori_core.ipc_bus import send_ipc_message
                send_ipc_message("SETTINGS\t" + json.dumps({"models": models}, ensure_ascii=False))
                return

    def _music_source_changed(self, path):
        self.broadcast("NATIVE_MUSIC_SOURCE\t" + json.dumps({"path": path}))

    def _sync_music(self, settings=None):
        settings = settings or {}
        enabled = settings.get("music_bounce_enabled", self.cfg.get("music_bounce_enabled", False))
        hidden = settings.get("hide_live2d_model", self.cfg.get("hide_live2d_model", False))
        if "music_bounce_enabled" in settings or "hide_live2d_model" in settings:
            for role in self.roles.values():
                role.pop("music_active", None)
        self._music.set_running(enabled and not hidden and any(
            role.get("music_active", True) for role in self.roles.values()))

    def close(self):
        if self._closed:
            return
        self._closed = True
        for worker in list(self._outfit_workers.values()):
            worker.cancel()
            # Cancelling closes the active HTTP response; retain the worker
            # until its QThread has actually stopped before releasing it.
            worker.wait(1500)
        from pathlib import Path
        for path in self._captures:
            Path(path).unlink(missing_ok=True)
        self._captures.clear()
        self.rust_radial.close()
        if self._radial_plugins:
            self._radial_plugins.close()
            self._radial_bridge.close()
        self._music.close()
        for overlay in list(self._overlays.values()): overlay.close()
        self._overlays.clear()
        self.rust_chat.close()
        if self._plugin_bridge:
            self._plugin_bridge.close()
