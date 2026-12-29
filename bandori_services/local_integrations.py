"""Main-process HTTP endpoints and serialized access to external conversations."""
from contextlib import contextmanager
import json
import threading

from bandori_core.i18n_manager import tr as _tr
from bandori_core.process_utils import clamp_int


class LocalIntegrations:
    def __init__(self, cfg, post, deliver):
        self.cfg = cfg
        self.post = post
        self.deliver = deliver
        self.ai_server = self.chat_server = None
        self._lock = threading.RLock()
        self._db = None
        self._closed = False

    @contextmanager
    def database(self):
        # HTTP handler threads and the GUI share this one lazy connection.
        # Never wait for a GUI delivery while holding its lock.
        with self._lock:
            if self._closed:
                raise RuntimeError("Chat integration is shutting down")
            if self._db is None:
                from bandori_core.database_manager import DatabaseManager

                self._db = DatabaseManager()
            yield self._db

    def close_database(self):
        with self._lock:
            self._closed = True
            db, self._db = self._db, None
            if db is not None:
                db.close()

    def stop_ai_status_server(self):
        server, self.ai_server = self.ai_server, None
        if server is not None:
            server.stop()

    def stop_chat_integration_server(self):
        server, self.chat_server = self.chat_server, None
        if server is not None:
            server.stop()

    def init_ai_status_server(self):
        self.stop_ai_status_server()
        if not self.cfg.get("ai_status_port_enabled", False):
            return
        from bandori_services.ai_status_server import AiStatusHttpServer
        from bandori_services.local_port_security import ensure_local_port_token

        port = clamp_int(self.cfg.get("ai_status_port", 38472), 1024, 65535, 38472)
        token = ensure_local_port_token(self.cfg, "ai_status_token")

        def on_ai_event(event: dict):
            payload = json.dumps(event, ensure_ascii=False)
            self.post(f"AI_EVENT\t{payload}")

        try:
            server = AiStatusHttpServer(port, token, on_ai_event)
            server.start()
        except OSError as exc:
            print(f"AI status port failed to start on 127.0.0.1:{port}: {exc}")
            return
        self.ai_server = server

    def format_chat_overlay(self, summary: dict) -> str:
        threads = summary.get("threads", []) if isinstance(summary, dict) else []
        lines = []
        for thread in threads[:5]:
            label = thread.get("thread_name") or thread.get("thread_id") or "default"
            platform = thread.get("platform") or "chat"
            unread = int(thread.get("unread_count") or 0)
            lines.append(f"[{platform}] {label}（{unread}）")
            for message in (thread.get("messages") or [])[-3:]:
                sender = message.get("sender_name") or message.get("sender_id") or "unknown"
                content = (message.get("content") or "").replace("\r", " ").replace("\n", " ").strip()
                if len(content) > 80:
                    content = content[:80] + "..."
                lines.append(f"{sender}: {content}")
        return "\n".join(lines)

    def broadcast_chat_overlay(self, event: dict, stored: dict):
        summary = stored.get("unread", {}) if isinstance(stored, dict) else {}
        total = int(summary.get("total_unread") or 0)
        if total <= 0:
            return False
        overlay = {
            "source": str(event.get("platform") or event.get("source") or "chat"),
            "state": "stream",
            "mode": "replace",
            "title": _tr("ChatIntegration.overlay_title", default="{count} 条未读消息", count=total),
            "text": self.format_chat_overlay(summary),
            "action": str(event.get("action") or "surprised"),
            "ttl_ms": int(event.get("ttl_ms") or 9000),
            "anchor_to_pet": True,
        }
        character = (event.get("character") or event.get("target_character") or "").strip()
        if character:
            overlay["character"] = character
        line = f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}"
        return self.deliver(line)

    def handle_chat_integration_message(self, event: dict) -> dict:
        with self.database() as db:
            stored = db.add_external_chat_message(event)
        if not stored.get("duplicate"):
            overlay_delivered = self.broadcast_chat_overlay(event, stored)
            # Queue acceptance is not a read acknowledgement: a later burst can
            # still replace an overlay before a pet consumes it. Only the
            # explicit /chat-read endpoint clears persisted unread messages.
            stored["overlay_delivered"] = overlay_delivered
        return stored

    def handle_chat_integration_read(self, data: dict) -> dict:
        with self.database() as db:
            result = db.mark_external_chat_read(
                data.get("platform") or "",
                data.get("thread_id") or data.get("conversation_id") or "",
            )
        overlay = {
            "source": "chat",
            "state": "clear",
            "mode": "replace_raw",
            "text": "",
            "ttl_ms": 1,
        }
        self.post(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")
        return result

    def init_chat_integration_server(self):
        self.stop_chat_integration_server()
        if not self.cfg.get("chat_integration_enabled", False):
            return
        from bandori_chat.chat_integration_server import ChatIntegrationHttpServer
        from bandori_services.local_port_security import ensure_local_port_token

        port = clamp_int(self.cfg.get("chat_integration_port", 38473), 1024, 65535, 38473)
        token = ensure_local_port_token(self.cfg, "chat_integration_token")
        try:
            server = ChatIntegrationHttpServer(
                port,
                token,
                self.handle_chat_integration_message,
                self.handle_chat_integration_read,
            )
            server.start()
        except OSError as exc:
            print(f"Chat integration port failed to start on 127.0.0.1:{port}: {exc}")
            return
        self.chat_server = server
