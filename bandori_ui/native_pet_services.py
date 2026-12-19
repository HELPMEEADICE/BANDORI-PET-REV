"""UI-side services for native pets. Lives in main.py's process, never in Rust.

Owns menus, chat windows, compact overlays, plugin services, and persistence.
The native process owns all pet pixels, animation, input and window behavior.
"""
import json
import random
import uuid

from PySide6.QtCore import QObject, QPoint, QProcess, QRect, QTimer, Signal
from PySide6.QtGui import QGuiApplication

from bandori_core.ipc_bus import radial_command_queue_key, radial_event_queue_key
from bandori_core import native_chat
from bandori_core.process_utils import app_base_dir, process_program_and_args
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue


class NativePetServices(QObject):
    screen_conditions_changed = Signal()

    def __init__(self, app, config, manager, broadcast, open_settings, children):
        super().__init__(app)
        self._children = children
        self.cfg = config
        self.manager = manager
        self.broadcast = broadcast
        self.open_settings = open_settings
        self.roles = {}
        self._menus = {}
        self._chats = {}
        self._overlays = {}
        self.rust_chat = native_chat.RustChatRuntime(self, children) if native_chat.enabled() else None
        self._surface_controller = None
        self._plugin_bridge = None
        from bandori_audio.music_bounce import NativeMusicService
        self._music = NativeMusicService(self, self._music_source_changed)
        self._closed = False
        self._captures = {}
        self._outfit_workers = {}
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._poll)
        self._connect_plugins(app)

    def _connect_plugins(self, app):
        from plugin_system.bridge import PluginComponentBridge
        bridge = PluginComponentBridge("pet", app)
        self._plugin_bridge = bridge

        def target(payload):
            character = str((payload or {}).get("character", ""))
            return character or next(iter(self.roles), "")

        bridge.register_service("pet.info", lambda p: self.roles.get(target(p), {}), permission="pet.read")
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

    def configure_models(self, models):
        active = {model.get("character"): model for model in models}
        for char in set(self.roles) - set(active):
            self.roles.pop(char, None)
            overlay = self._overlays.pop(char, None)
            if overlay:
                overlay.close()
            state = self._menus.get(char)
            if state:
                self._children.retire(state["process"])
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
                and pos.get("w", 0) > 0 and pos.get("h", 0) > 0):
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
        if isinstance(overlay, native_chat.CompactProxy):
            overlay.conversation_left((user, char, conv))
            return
        if overlay and overlay._pending_assistant and overlay._pending_assistant.identity == (user, char, conv):
            overlay.invalidate_screen_history()

    def present_screen(self, ctx, text):
        char = ctx["character"]
        if not ctx["instance"] or self.screen_instance(char) != ctx["instance"]:
            return "target"
        overlay = self._ensure_overlay(char)
        return overlay.present_screen(ctx, text, lambda: self._position_overlay(char, overlay))

    def control(self, character, command, **data):
        data.update(character=character, command=command)
        self.broadcast("NATIVE_CONTROL\t" + json.dumps(data, ensure_ascii=False))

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
            if role.get("instance") != event.get("instance") and char in self._overlays:
                self._overlays[char].invalidate_screen_history()
            role.update(instance=event.get("instance", ""), visible=False, pressed=False, position={})
            self.screen_conditions_changed.emit()
            # A restarted pet attaches at the tail of the control queue.
            role.pop("music_active", None)
            self._sync_music()
            self._music_source_changed(self._music.path)
            if self.cfg.get("compact_ai_window_enabled", False) and not self.cfg.get("compact_ai_window_auto_hide", False):
                self._ensure_overlay(char).show()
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
        elif kind == "context_menu":
            self.show_menu(char, data)
        elif kind == "double_click":
            from bandori_core.action_bus import publish_user_poke
            publish_user_poke(char, source="live2d")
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
            self._sync_music(data)
            from bandori_core.relationship_memory import user_key_from_config
            if rust_chat := getattr(self, "rust_chat", None):
                rust_chat.sync_settings()
            for overlay in self._overlays.values():
                if isinstance(overlay, native_chat.CompactProxy):
                    overlay.settings_changed(data, user_key_from_config(self.cfg))
                    continue
                if data.get("screen_awareness_enabled") is False or overlay._chat_user_key != user_key_from_config(self.cfg):
                    overlay.invalidate_screen_history()
            if "compact_ai_window_enabled" in data:
                auto_hide = self.cfg.get("compact_ai_window_auto_hide", False)
                for char in self.roles:
                    overlay = self._overlays.get(char)
                    if data["compact_ai_window_enabled"] and not auto_hide:
                        overlay = self._ensure_overlay(char)
                    if overlay is not None:
                        overlay.apply_compact_setting(data["compact_ai_window_enabled"])
            reset_position = bool(data.get("compact_ai_window_reset_position", False))
            for char, overlay in self._overlays.items():
                if not isinstance(overlay, native_chat.CompactProxy):
                    overlay.refresh_theme()
                if reset_position:
                    overlay.reset_position_offset()
                    self._position_overlay(char, overlay)
                if not isinstance(overlay, native_chat.CompactProxy):
                    overlay.apply_auto_hide_setting()
            return
        char = str(data.get("character") or data.get("target_character") or "")
        if command == "PEER_OFFLINE":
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
            was_ready = bool(self.screen_instance(char))
            role["position"] = data
            if bool(self.screen_instance(char)) != was_ready:
                self.screen_conditions_changed.emit()
            overlay = self._overlays.get(char)
            if overlay and (isinstance(overlay, native_chat.CompactProxy) or overlay.isVisible()):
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
            self._position_overlay(char, overlay)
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
        elif inside and not overlay.isVisible():
            self._position_overlay(char, overlay)
        overlay.set_pet_hovered(inside, reveal=reveal)

    def _ensure_overlay(self, char):
        overlay = self._overlays.get(char)
        if overlay is None and (rust_chat := getattr(self, "rust_chat", None)):
            overlay = rust_chat.overlay(char)
            self._overlays[char] = overlay
        if overlay is None:
            from bandori_chat.compact_ai_window import CompactAIWindow
            overlay = CompactAIWindow(char, self.manager, self.cfg)
            if isinstance(self.parent(), QGuiApplication) and self.parent().platformName().startswith("wayland"):
                from wayland.controller import create_surface_controller
                from wayland.types import StackMode

                if self._surface_controller is None:
                    self._surface_controller = create_surface_controller(self)
                overlay.attach_surface_controller(self._surface_controller, StackMode.TOP)
            overlay.action_triggered.connect(lambda action, c=char: self.broadcast(f"ACTION\t{c}\t{action}"))
            overlay.history_changed.connect(lambda data: self.broadcast("SCREEN_HISTORY\t" + json.dumps(data)))
            self._overlays[char] = overlay
        self._position_overlay(char, overlay)
        return overlay

    def _position_overlay(self, char, overlay):
        pos = self.roles.get(char, {}).get("position", {})
        x, y = int(pos.get("x", 100)), int(pos.get("y", 100))
        w, h = int(pos.get("w", 400)), int(pos.get("h", 0))
        scale = pos.get("wayland_scale")
        if isinstance(scale, (int, float)) and scale > 0:
            x, y, w, h = (round(value / scale) for value in (x, y, w, h))
        elif pos.get("output_origin") and pos.get("scale", 0) > 0:
            ox, oy = pos["output_origin"]
            scale = pos["scale"]
            x, y = ox + round((x - ox) / scale), oy + round((y - oy) / scale)
            w, h = round(w / scale), round(h / scale)
        if isinstance(overlay, native_chat.CompactProxy):
            app = QGuiApplication.instance()
            screen = None
            if isinstance(app, QGuiApplication):
                screen = app.screenAt(QRect(x, y, w, h).center()) or app.primaryScreen()
            overlay.position(x, y, w, h, screen=screen)
            return
        default = QPoint(x + w // 2 - overlay.width() // 2, y - overlay.height() - 8)
        overlay.place_near_pet(QRect(x, y, w, h), default)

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

    def open_chat(self, char):
        if self._closed or self._children.shutting_down:
            return
        existing = self._chats.get(char)
        if existing and existing.state() != QProcess.ProcessState.NotRunning:
            self.broadcast(f"FOCUS_CHAT\t{char}")
            return
        pos = self.roles.get(char, {}).get("position", {})
        args = [
            "--character", char, "--pet-x", str(int(pos.get("x", 100))),
            "--pet-y", str(int(pos.get("y", 100))), "--pet-w", str(int(pos.get("w", 400))),
            "--pet-h", str(int(pos.get("h", 500))), "--group-characters", json.dumps(list(self.roles)),
            "--start-private-chat",
        ]
        if rust_chat := getattr(self, "rust_chat", None):
            rust_chat.open_chat(args, focus=char)
            return
        program, args = process_program_and_args(str(app_base_dir()), "chat_process.py", args)
        process = QProcess(self._children)
        process.setProgram(program)
        process.setArguments(args)
        process.setWorkingDirectory(str(app_base_dir()))
        self._chats[char] = process
        self._children.start(process, lambda child: self._chat_finished(char, child))

    def _chat_finished(self, char, process):
        if self._chats.get(char) is process:
            self._chats.pop(char, None)

    def show_menu(self, char, position):
        if self._closed or self._children.shutting_down:
            return
        from bandori_core.i18n_manager import tr
        state = self._menus.get(char)
        if state is None:
            name = "neocari-menu-" + uuid.uuid4().hex
            commands = SharedMemoryLineQueue.create(radial_command_queue_key(name), slot_count=8, slot_size=8192)
            events = SharedMemoryLineQueue.create(radial_event_queue_key(name), slot_count=8, slot_size=4096)
            program, args = process_program_and_args(str(app_base_dir()), "radial_menu_process.py", ["--channel-name", name])
            process = QProcess(self._children)
            process.setProgram(program)
            process.setArguments(args)
            process.setWorkingDirectory(str(app_base_dir()))
            state = {"commands": commands, "events": events, "process": process, "ready": False, "pending": None}
            self._menus[char] = state
            self._timer.start()
            self._children.start(process, lambda _: self._menu_finished(char, state),
                                 request_stop=lambda: commands.publish("EXIT"))
        items = []
        for action, glyph, color in (("chat", "💬", [138,43,226]), ("costume", "👗", [220,50,120]), ("motion", "🎬", [30,144,255]), ("pixel", "2D", [124,92,210])):
            if action == "pixel" and self.roles.get(char, {}).get("mode") != "pixel" and not all(
                (app_base_dir() / "pixels" / name).is_file() for name in (char + ".webp", "frames.json")
            ):
                continue
            items.append({"action": action, "label": tr("PetWindow.radial_" + action), "glyph": glyph, "color": color, "enabled": True})
        # The menu process converts the captured native point with its own Qt
        # screen geometry. Keep the monitor metadata through this relay.
        payload = dict(position)
        payload.update(locked=bool(self.cfg.get("drag_locked", False)), items=items)
        state["pending"] = "SHOW\t" + json.dumps(payload, ensure_ascii=False)

    def _menu_finished(self, char, state):
        if self._menus.get(char) is state:
            self._menus.pop(char, None)
        if not self._menus:
            self._timer.stop()
        state["commands"].close()
        state["events"].close()

    def _poll(self):
        if self._children.shutting_down:
            return
        for char, state in list(self._menus.items()):
            for line in state["events"].read_available():
                if line == "READY":
                    state["ready"] = True
                elif line.startswith("ACT\t"):
                    action = line.split("\t", 1)[1]
                    if action == "chat": self.open_chat(char)
                    elif action == "costume": self.open_settings(f"OPEN_SETTINGS\tcostumes\t{char}")
                    elif action == "motion": self.control(char, "motion")
                    elif action == "pixel": self._toggle_pixel(char)
                elif line.startswith("LOCK\t"):
                    locked = line.endswith("1")
                    self.cfg.load()
                    self.cfg.set("drag_locked", locked)
                    self.cfg.save()
                    self.broadcast("SETTINGS\t" + json.dumps({"drag_locked": locked}))
            if state["ready"] and state["pending"] and state["commands"].publish(state["pending"]):
                state["pending"] = None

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
        self._timer.stop()
        self._music.close()
        for overlay in list(self._overlays.values()): overlay.close()
        self._overlays.clear()
        if rust_chat := getattr(self, "rust_chat", None):
            rust_chat.close()
        if self._surface_controller is not None:
            self._surface_controller.close()
        for state in tuple(self._menus.values()):
            self._children.retire(state["process"])
        for process in tuple(self._chats.values()):
            self._children.retire(process)
        if self._plugin_bridge:
            self._plugin_bridge.close()
