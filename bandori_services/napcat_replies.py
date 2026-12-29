"""One Qt-owned NapCat connection and the replies issued for that connection."""
import json
import logging

from PySide6.QtCore import QObject, Qt, QTimer, SIGNAL
from shiboken6 import isValid

from bandori_core.i18n_manager import tr as _tr
from bandori_services.onebot_message import onebot_event_mentions_self


class NapcatReplies:
    def __init__(self, app, cfg, selection, local, broadcast):
        self.app = app
        self.cfg = cfg
        self.selection = selection
        self.local = local
        self.broadcast = broadcast
        self.client = None
        self.workers = {}

    def stop(self):
        client, self.client = self.client, None
        if client is not None:
            client.stop()
            client.deleteLater()
        self._cancel_replies()

    def _cancel_replies(self):
        # Keep cancelled workers owned until QThread reports actual exit.
        for worker, timer in tuple(self.workers.items()):
            if timer.isActive():
                timer.stop()
                worker.cancel()

    def start(self):
        self.stop()
        if not self.cfg.get("napcat_enabled", False):
            return
        from bandori_services.napcat_adapter import NapcatClient

        ws_url = str(self.cfg.get("napcat_ws_url", "") or "").strip()
        if not ws_url:
            return
        token = str(self.cfg.get("napcat_access_token", "") or "").strip()

        def receive(event):
            if client is self.client:
                self.handle_napcat_message(event)

        def status_changed(status):
            # Automatic WebSocket reconnects reuse the same client object.
            if self.client is client and status in ("error", "disconnected"):
                self._cancel_replies()

        client = NapcatClient(ws_url, token, receive, parent=self.app)
        client.status_changed.connect(status_changed)
        self.client = client
        try:
            client.start()
        except Exception:
            self.stop()
            raise
        self._napcat_apply_retention(startup=True)

    def _napcat_should_reply(self, event: dict) -> bool:
        if not self.cfg.get("napcat_auto_reply_enabled", False):
            return False
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        if not isinstance(raw_event, dict):
            return False
        message_type = str(raw_event.get("message_type") or "").lower()
        if message_type == "group":
            if self.cfg.get("napcat_reply_group_at_only", True):
                return onebot_event_mentions_self(raw_event)
            return True
        return bool(self.cfg.get("napcat_reply_private", True))

    def _napcat_reply_character(self) -> str:
        explicit = str(self.cfg.get("napcat_reply_character", "") or "").strip()
        if explicit:
            return explicit
        models = self.cfg.get("models", [])
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict) and item.get("character"):
                    return str(item["character"])
        return self.selection["char"]

    def _napcat_chat_type(self, event: dict) -> str:
        chat_type = str(event.get("chat_type") or "").lower() if isinstance(event, dict) else ""
        if chat_type in ("group", "private"):
            return chat_type
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        if isinstance(raw_event, dict) and str(raw_event.get("message_type") or "").lower() == "group":
            return "group"
        return "private"

    def _napcat_should_save(self, chat_type: str) -> bool:
        policy = str(self.cfg.get("napcat_save_policy", "all") or "all").lower()
        if policy == "overlay_only":
            return False
        if policy == "private_only":
            return chat_type != "group"
        return True

    def broadcast_napcat_transient_overlay(self, event: dict):
        # Notification-only path for messages we are NOT persisting (save policy
        # = overlay_only, or private_only applied to a group message). Shows the
        # single incoming message in the floating window without a DB write.
        content = str(event.get("text") or event.get("content") or "")
        content = content.replace("\r", " ").replace("\n", " ").strip()
        if not content:
            return
        if len(content) > 80:
            content = content[:80] + "..."
        sender = str(event.get("sender_name") or event.get("sender_id") or "").strip()
        body = f"{sender}: {content}" if sender else content
        overlay = {
            "source": str(event.get("platform") or "qq"),
            "state": "stream",
            "mode": "replace",
            "title": str(event.get("thread_name") or "").strip()
            or _tr("ChatIntegration.overlay_new_message", default="新消息"),
            "text": body,
            "action": "surprised",
            "ttl_ms": 9000,
            "anchor_to_pet": True,
        }
        self.broadcast(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")

    def _napcat_apply_retention(self, *, startup=False):
        # Auto-delete expired records for chat types whose retention mode is "auto".
        try:
            with self.local.database() as db:
                # Each insert already caps its own group in the Rust transaction.
                if startup:
                    db.prune_external_group_chat_limit()
                if str(self.cfg.get("napcat_group_retention_mode", "manual") or "manual").lower() == "auto":
                    db.purge_external_chat_older_than(self.cfg.get("napcat_group_retention_days", 7), chat_type="group")
                if str(self.cfg.get("napcat_private_retention_mode", "manual") or "manual").lower() == "auto":
                    db.purge_external_chat_older_than(self.cfg.get("napcat_private_retention_days", 30), chat_type="private")
        except Exception as exc:
            print(f"NapCat retention cleanup failed: {exc}")

    def handle_napcat_message(self, event: dict):
        duplicate = False
        if self._napcat_should_save(self._napcat_chat_type(event)):
            try:
                stored = self.local.handle_chat_integration_message(event)
                duplicate = bool(stored.get("duplicate"))
            except Exception as exc:
                print(f"NapCat message handling failed: {exc}")
                return
            self._napcat_apply_retention()
        else:
            self.broadcast_napcat_transient_overlay(event)
        if not duplicate and self._napcat_should_reply(event):
            self._napcat_generate_reply(event)

    def _napcat_generate_reply(self, event: dict):
        from bandori_llm.llm_manager import NonStreamWorker, build_system_prompt, strip_action_tags

        api_url = str(self.cfg.get("llm_api_url", "") or "").strip()
        api_key = str(self.cfg.get("llm_api_key", "") or "").strip()
        model_id = str(self.cfg.get("llm_model_id", "") or "").strip()
        if not api_url or not api_key or not model_id:
            return
        character = self._napcat_reply_character()
        system_prompt = build_system_prompt(character, self.cfg)
        if not system_prompt:
            return
        sender_name = str(event.get("sender_name") or "对方")
        user_text = f"{sender_name}：{event.get('text') or ''}".strip()
        try:
            with self.local.database() as db:
                context = db.external_chat_context_text(
                    platform=str(event.get("platform") or ""),
                    thread_id=str(event.get("thread_id") or ""),
                    chat_type=self._napcat_chat_type(event),
                )
        except Exception:
            context = ""
        if context:
            user_text += "\n\n【最近外部聊天上下文】\n" + context
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]
        enable_thinking = self.cfg.get("llm_enable_thinking", None)
        worker = NonStreamWorker(api_url, api_key, model_id, messages, enable_thinking, self.app)
        raw_event = event.get("raw_event") if isinstance(event, dict) else None
        client = self.client
        timer = QTimer(worker)
        timer.setSingleShot(True)
        timer.setInterval(130_000)

        def finished(full_text, _reasoning, _actions):
            # Both a timeout and a reconnect revoke permission to send.
            if client is not self.client or not isValid(timer) or not timer.isActive():
                return
            timer.stop()
            clean = strip_action_tags(full_text)
            if clean and client is not None and isinstance(raw_event, dict):
                reply_sent = client.send_reply(
                    raw_event,
                    clean,
                    mention_sender=bool(self.cfg.get("napcat_reply_mention_sender", True)),
                )
                if reply_sent:
                    overlay = {
                        "source": "napcat",
                        "state": "stream",
                        "mode": "replace",
                        "title": _tr("ChatIntegration.napcat_reply_title", default="已回复 QQ"),
                        "text": clean,
                        "action": "smile",
                        "ttl_ms": 9000,
                        "anchor_to_pet": True,
                        "character": character,
                    }
                    self.local.post(f"CHAT_EVENT\t{json.dumps(overlay, ensure_ascii=False)}")
                else:
                    print("NapCat auto-reply could not be queued: connection is unavailable")

        def release():
            self.workers.pop(worker, None)
            worker.deleteLater()

        worker.finished.connect(finished, Qt.ConnectionType.QueuedConnection)
        worker.error.connect(lambda message: logging.warning("NapCat auto-reply failed: %s", message))
        # NonStreamWorker.finished(str, str, list) is a result, and cancellation
        # emits no result at all. Connect explicitly to the base thread signal.
        QObject.connect(worker, SIGNAL("finished()"), release, Qt.ConnectionType.QueuedConnection)
        timer.timeout.connect(worker.cancel)
        self.workers[worker] = timer
        try:
            timer.start()
            worker.start()
        except Exception:
            timer.stop()
            release()
            raise
