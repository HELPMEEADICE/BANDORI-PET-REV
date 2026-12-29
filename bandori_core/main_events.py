"""The UI subscriber of the native router. It never forwards native copies."""
import json
import logging

from bandori_core.settings_bus import settings_stdout_command
from bandori_models.outfit_description_config import (
    OUTFIT_DESCRIPTIONS_KEY,
    normalize_outfit_descriptions,
    outfit_description_key,
)


class BusinessEvents:
    def __init__(self, ipc, ingress, services, pets, cfg, screen_conditions_changed, open_settings):
        self.ipc = ipc
        self.ingress = ingress
        self.services = services
        self.pets = pets
        self.cfg = cfg
        self.screen_conditions_changed = screen_conditions_changed
        self.open_settings = open_settings

    def dispatch(self):
        events = self.ipc.drain()
        for sender, line in events:
            try:
                self.handle(line, sender)
            except Exception:
                # One failing UI handler must not discard an already dequeued
                # settings commit or first-run launch later in the batch.
                logging.exception("IPC business handler failed for %s", line.partition("\t")[0][:64])
        return bool(events)

    def handle(self, line: str, source_peer_id: str):
        services = self.services
        if line.startswith("CHAT_INTERACTION\t"):
            self.screen_conditions_changed()
        elif line.startswith("CONVERSATION_LEFT\t"):
            services.conversation_left(*json.loads(line.partition("\t")[2]))
        elif line.startswith("NATIVE_EVENT\t"):
            if not self.pets.owns(source_peer_id):
                return
            event = json.loads(line.partition("\t")[2])
            event["instance"] = source_peer_id
            services.handle_event(event)
        elif line.startswith("OUTFIT_DESCRIPTION\t"):
            try:
                entry = json.loads(line.split("\t", 1)[1])
            except (json.JSONDecodeError, IndexError):
                return
            if not isinstance(entry, dict):
                return
            character = str(entry.get("character", "") or "").strip()
            costume = str(entry.get("costume", "") or "").strip()
            normalized = normalize_outfit_descriptions({
                outfit_description_key(character, costume): entry,
            })
            if not normalized:
                return
            self.cfg.load()
            descriptions = normalize_outfit_descriptions(
                self.cfg.get(OUTFIT_DESCRIPTIONS_KEY, {})
            )
            descriptions.update(normalized)
            self.cfg.set(OUTFIT_DESCRIPTIONS_KEY, descriptions)
            self.cfg.save()
        elif line.startswith("OPEN_SETTINGS"):
            self.open_settings(line)
        elif line == "SETTINGS_DRAINED":
            self.ingress.drained(source_peer_id)
        elif settings_stdout_command(line):
            self.ingress.receive(line, source_peer_id)
        else:
            # Rust has already delivered any native copies. UI listeners never republish.
            services.handle_line(line)
