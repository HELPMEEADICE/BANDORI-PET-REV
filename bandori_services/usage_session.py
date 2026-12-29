"""Own the usage database and its timer on the application thread."""
import logging

from PySide6.QtCore import QTimer


class UsageSession:
    def __init__(self, app):
        self._db = None
        self._session_id = None
        self._closed = False
        self._timer = QTimer(app)
        self._timer.setInterval(300_000)
        self._timer.timeout.connect(self._heartbeat)

    def start(self):
        if self._closed or self._db is not None:
            return
        from bandori_core.database_manager import DatabaseManager

        db = DatabaseManager()
        try:
            self._session_id = db.start_usage_session()
        except Exception:
            db.close()
            raise
        self._db = db
        self._timer.start()

    def _heartbeat(self):
        if self._db is not None:
            try:
                self._db.heartbeat_usage_session(self._session_id)
            except Exception:
                logging.exception("Usage heartbeat failed")

    def close(self):
        self._closed = True
        self._timer.stop()
        db, self._db = self._db, None
        session_id, self._session_id = self._session_id, None
        if db is not None:
            try:
                db.end_usage_session(session_id)
            finally:
                db.close()
