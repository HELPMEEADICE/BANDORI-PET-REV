from __future__ import annotations

from settings_window.transactions import SavedValues, commit_settings, config_action, storage_task
import io
import socket
import ssl
import time
from concurrent.futures import CancelledError
from copy import copy
from datetime import datetime
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool
from qfluentwidgets import TextEdit as FluentTextEdit
from shiboken6 import isValid

from bandori_core.config_manager import DEFAULT_USER_PROFILE_KEY
from bandori_core.process_utils import clamp_int
from settings_window.constants import (
    QApplication, BodyLabel, FluentIcon, InfoBar, InfoBarPosition, QLabel, LineEdit, QMessageBox,
    PrimaryPushButton, PushButton, QHBoxLayout, QIntValidator, QPixmap, QSizePolicy, Qt,
    QVBoxLayout, QWidget, Signal, SwitchButton, _tr,
)
from settings_window.setting_cards import SettingsComboBox, SettingsGroup, page_layout, setting_hint
from settings_window.widgets import PageRefreshTimer


def _qr_png(uri):
    try:
        import qrcode
        from qrcode.exceptions import DataOverflowError
    except ImportError:
        return b""
    try:
        image = qrcode.make(uri, box_size=1, border=4).convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    except (DataOverflowError, ImportError, OSError, ValueError):
        return b""  # The text alternative remains usable.


def _pairing_task(client, snapshot, profile, port, cancelled):
    if cancelled():
        return None
    if client is not None:
        result = client.worker_call(
            "companion.issue_pairing", {"profile_key": profile, "port": port}, cancelled, timeout=15,
        )
        if cancelled():
            return None
        uri, expires = result["uri"], int(result["expiresAt"])
    else:
        from bandori_companion.companion_security import CompanionSecurityStore, local_host_candidates

        hosts = local_host_candidates() or ["127.0.0.1"]
        if cancelled():
            return None
        result = CompanionSecurityStore(snapshot).issue_pairing(
            profile_key=profile, host_candidates=hosts, port=port,
        )
        uri, expires = result["uri"], int(result["payload"]["expiresAt"])
    if not isinstance(uri, str) or not uri:
        raise ValueError("Missing pairing URI")
    return uri, expires, _qr_png(uri)


def _revoke_task(client, snapshot, device_id, cancelled):
    if cancelled():
        return False
    if client is not None:
        return client.worker_call("companion.revoke", {"device_id": device_id}, cancelled, timeout=10) is True
    from bandori_companion.companion_security import CompanionSecurityStore

    return CompanionSecurityStore(snapshot).revoke(device_id)


def _service_state(config, port):
    # Only the service and the explicit pairing action may create an identity.
    # Probe the same pinned public key without generating credentials on a timer.
    from bandori_companion.companion_security import CompanionSecurityStore
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    def public_key(cert):
        return cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    cert_path, _ = CompanionSecurityStore(config).identity_paths()
    expected = public_key(x509.load_pem_x509_certificate(cert_path.read_bytes()))
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=0.25) as raw:
        with context.wrap_socket(raw, server_hostname="BandoriPet") as secure:
            actual = public_key(x509.load_der_x509_certificate(secure.getpeercert(binary_form=True)))
    return "running" if actual == expected else "occupied"


class _ProbeSignals(QObject):
    finished = Signal(object)


class _ServiceProbe(QRunnable):
    """Keep DNS, TLS and the chat process's device snapshot off the GUI thread."""

    def __init__(self, config, port, revision):
        super().__init__()
        self.config = copy(config)
        self.port = port
        self.revision = revision
        self.signals = _ProbeSignals()

    def run(self):
        state, addresses, saved = "starting", [], {}
        try:
            from bandori_companion.companion_security import local_host_candidates

            for host in local_host_candidates() or ["127.0.0.1"]:
                addresses.append(f"[{host}]:{self.port}" if ":" in host else f"{host}:{self.port}")
            state = _service_state(self.config, self.port)
        except Exception:
            # The app can be waiting for its certificate or the chat service to start.
            pass
        try:
            saved = self.config.saved_values(("companion_paired_devices", "companion_pairing_expires_at"))
        except Exception:
            # A transient config read failure must not stall the next refresh.
            pass
        self.signals.finished.emit((self.revision, state, addresses, saved))


class _PairingBox(QWidget):
    """Stack the QR code and its text alternative in a narrow window."""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        direction = QHBoxLayout.Direction
        self.layout().setDirection(direction.TopToBottom if self.width() < 520 else direction.LeftToRight)


class CompanionPageMixin:
    def _build_companion_page(self):
        page = self._make_theme_widget(QWidget())
        layout = page_layout(
            page, _tr("SettingsWindow.companion_title"), _tr("SettingsWindow.companion_subtitle"),
            accent="#2563eb", name="Companion",
        )
        self._companion_probe = None
        self._companion_busy = False
        self._companion_revision = 0
        self._companion_expires = 0
        self._companion_device_rows = None

        service = self._companion_service = SettingsGroup(
            layout, _tr("SettingsWindow.companion_service"), FluentIcon.LINK,
        )
        self._companion_service_status = service.summary
        service.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._companion_enabled = SwitchButton(service.body)
        service.add_row(
            _tr("SettingsWindow.companion_enabled"), self._companion_enabled,
            _tr("SettingsWindow.companion_save_hint"),
        )
        self._companion_capability_status = setting_hint("", service.body)
        service.body_layout.addWidget(self._companion_capability_status)
        self._build_companion_options(layout)
        save = self._companion_save_button = PrimaryPushButton(
            FluentIcon.SAVE, _tr("SettingsWindow.companion_save"), page,
        )
        save.setFixedHeight(36)
        save.clicked.connect(lambda: self._save_companion_config())
        layout.addWidget(save)
        self._build_companion_pairing(layout)
        devices = SettingsGroup(layout, _tr("SettingsWindow.companion_devices"), FluentIcon.PHONE)
        self._companion_devices_widget = devices.body
        self._companion_devices_layout = devices.body_layout
        self._load_companion_config()
        self._companion_status_timer = PageRefreshTimer(page, 3000, self._refresh_companion_service_status)
        return page

    def _build_companion_options(self, layout):
        group = self._companion_options = SettingsGroup(
            layout, _tr("SettingsWindow.companion_options"), FluentIcon.SETTING, collapsible=True,
        )
        name = self._companion_name = LineEdit(group.body)
        name.setObjectName("companionDesktopNameInput")
        name.setPlaceholderText(socket.gethostname())
        name.setFixedHeight(36)
        group.add_field(_tr("SettingsWindow.companion_name"), name)

        port = self._companion_port = LineEdit(group.body)
        port.setObjectName("companionPortInput")
        port.setValidator(QIntValidator(1024, 65535, port))
        port.setPlaceholderText("38474")
        port.setFixedSize(156, 36)
        group.add_row(_tr("SettingsWindow.companion_port"), port, "1024–65535")
        group.divider()
        route = self._companion_tts_route = SettingsComboBox(group.body)
        route.addItem(_tr("SettingsWindow.companion_tts_origin"), userData="origin")
        route.addItem(_tr("SettingsWindow.companion_tts_both"), userData="both")
        route.setFixedHeight(36)
        group.add_field(_tr("SettingsWindow.companion_tts_route"), route)
        port.textChanged.connect(self._refresh_companion_summary)
        route.currentIndexChanged.connect(self._refresh_companion_summary)

    def _refresh_companion_summary(self):
        self._companion_options.setSummary(
            f"{_tr('SettingsWindow.companion_port')} {self._companion_port.text() or '38474'}"
            f"  ·  TTS  {self._companion_tts_route.currentText()}"
        )

    def _build_companion_pairing(self, layout):
        group = SettingsGroup(layout, _tr("SettingsWindow.companion_pairing"), FluentIcon.QRCODE)
        row = QHBoxLayout()
        row.setSpacing(12)
        hint = setting_hint(_tr("SettingsWindow.companion_pair_hint"), group.body)
        row.addWidget(hint, 1)
        pair = self._companion_pair_button = PushButton(FluentIcon.ADD, _tr("SettingsWindow.companion_pair"), group.body)
        pair.setAccessibleDescription(hint.text())
        pair.setFixedHeight(36)
        pair.clicked.connect(self._generate_companion_pairing)
        row.addWidget(pair)
        group.body_layout.addLayout(row)

        box = self._companion_pairing_box = _PairingBox(group.body)
        content = QHBoxLayout(box)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(14)
        qr = self._companion_qr = QLabel(box)
        qr.setFixedSize(220, 220)
        qr.setTextFormat(Qt.TextFormat.PlainText)
        qr.setWordWrap(True)
        qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr.setAccessibleName(_tr("SettingsWindow.companion_pairing"))
        content.addWidget(qr, 0, Qt.AlignmentFlag.AlignCenter)
        details = QVBoxLayout()
        help_text = setting_hint(_tr("SettingsWindow.companion_pair_help"), box)
        details.addWidget(help_text)
        uri = self._companion_pairing_uri = FluentTextEdit(box)
        uri.setObjectName("companionPairingUriInput")
        uri.setReadOnly(True)
        uri.setTabChangesFocus(True)
        uri.setAccessibleName(_tr("SettingsWindow.companion_copy_pairing"))
        uri.setAccessibleDescription(help_text.text())
        uri.setFixedHeight(94)
        uri.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        details.addWidget(uri)
        button = self._companion_copy_button = PushButton(
            FluentIcon.COPY, _tr("SettingsWindow.companion_copy_pairing"), box,
        )
        button.clicked.connect(self._copy_companion_pairing)
        details.addWidget(button)
        content.addLayout(details, 1)
        group.body_layout.addWidget(box)
        box.hide()

    def _load_companion_config(self):
        cfg = self._cfg or {}
        self._companion_enabled.setChecked(bool(cfg.get("companion_enabled", False)))
        self._companion_name.setText(str(cfg.get("companion_device_name", "") or ""))
        self._companion_port.setText(str(cfg.get("companion_port", 38474) or 38474))
        route = self._companion_tts_route
        route.setCurrentIndex(max(0, route.findData(cfg.get("companion_tts_routing", "origin"))))
        self._refresh_companion_summary()
        self._refresh_companion_devices()
        self._refresh_companion_service_status()

    def _refresh_companion_service_status(self):
        cfg = self._cfg or {}

        def capability(key, ready):
            state = "configured" if ready else "unconfigured"
            if ready and cfg.get(f"companion_{key}_last_error", ""):
                state = "failed"
            return _tr(f"SettingsWindow.companion_{state}")

        self._companion_capability_status.setText(_tr(
            "SettingsWindow.companion_capabilities",
            llm=capability("llm", all(cfg.get(key) for key in ("llm_api_url", "llm_api_key", "llm_model_id"))),
            tts=capability("tts", cfg.get("tts_enabled", False)),
        ))
        if not cfg.get("companion_enabled", False):
            self._companion_service.setSummary(_tr("SettingsWindow.companion_stopped"))
            self._clear_companion_pairing()
            return
        if self._companion_expires and time.time() * 1000 >= self._companion_expires:
            self._clear_companion_pairing()
        if not self._companion_service_status.text() or self._companion_service_status.text() == _tr("SettingsWindow.companion_stopped"):
            self._companion_service.setSummary(_tr("SettingsWindow.companion_starting"))
        if self._companion_probe is not None or not self._companion_service.isVisible():
            return
        port = clamp_int(cfg.get("companion_port"), 1024, 65535, 38474)
        task = self._companion_probe = _ServiceProbe(cfg, port, self._companion_revision)
        task.signals.finished.connect(self._apply_companion_probe, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def _apply_companion_probe(self, result):
        self._companion_probe = None
        revision, state, addresses, saved = result
        if not self._companion_service.isVisible() or self.isMinimized():
            return
        if revision != self._companion_revision or not self._cfg.get("companion_enabled", False):
            self._refresh_companion_service_status()
            return
        message = _tr(f"SettingsWindow.companion_{state}")
        if addresses:
            message += "  ·  " + ", ".join(addresses)
        self._companion_service.setSummary(message)
        if "companion_paired_devices" in saved:
            self._refresh_companion_devices(saved["companion_paired_devices"])
        expires = saved.get("companion_pairing_expires_at", self._companion_expires)
        if self._companion_expires and expires != self._companion_expires:
            self._clear_companion_pairing()

    @config_action
    def _save_companion_config(self, show_info=True) -> bool:
        if not self._cfg:
            return False
        previous = {}
        try:
            port = max(1024, min(65535, int(self._companion_port.text().strip() or "38474")))
            self._companion_port.setText(str(port))
            values = {
                "companion_enabled": self._companion_enabled.isChecked(),
                "companion_port": port,
                "companion_device_name": self._companion_name.text().strip() or socket.gethostname(),
                "companion_tts_routing": self._companion_tts_route.currentData() or "origin",
            }
            previous = {key: self._cfg.get(key) for key in values}
            for key, value in values.items():
                self._cfg.set(key, value)
            yield commit_settings(self)
        except Exception as exc:
            for key, value in previous.items():
                self._cfg.set(key, value)
            InfoBar.error(_tr("SettingsWindow.companion_save_failed"), str(exc), duration=4000, position=InfoBarPosition.TOP, parent=self)
            return False
        self._companion_revision += 1
        if previous["companion_port"] != port or previous["companion_device_name"] != values["companion_device_name"]:
            self._clear_companion_pairing()
            self._companion_service.setSummary(_tr("SettingsWindow.companion_starting"))
        signal = getattr(self, "settings_changed", None)
        if signal is not None:
            signal.emit(SavedValues(values))
        self._refresh_companion_service_status()
        if show_info:
            InfoBar.success(
                _tr("SettingsWindow.companion_saved"), _tr("SettingsWindow.companion_apply_hint"),
                duration=2500, position=InfoBarPosition.TOP, parent=self,
            )
        return True

    def _clear_companion_pairing(self):
        self._companion_expires = 0
        self._companion_qr.clear()
        self._companion_pairing_uri.clear()
        self._companion_pairing_box.hide()

    def _copy_companion_pairing(self):
        if not self._companion_expires or time.time() * 1000 >= self._companion_expires:
            self._clear_companion_pairing()
            return
        QApplication.clipboard().setText(self._companion_pairing_uri.toPlainText())
        InfoBar.success(_tr("SettingsWindow.companion_copied"), "", duration=2000, position=InfoBarPosition.TOP, parent=self)

    def _companion_pending(self, busy):
        self._companion_busy = busy
        if isValid(self):
            for button in (self._companion_pair_button, self._companion_save_button, self._companion_devices_widget):
                if isValid(button):
                    button.setEnabled(not busy)

    def _companion_profile(self):
        profile = self._cfg.active_user_profile() if hasattr(self._cfg, "active_user_profile") else {}
        return str(profile.get("key") or DEFAULT_USER_PROFILE_KEY)

    @config_action
    def _generate_companion_pairing(self):
        if self._companion_busy:
            return
        self._companion_pending(True)
        stop = Event()
        try:
            was_enabled = self._companion_enabled.isChecked()
            self._companion_enabled.setChecked(True)
            if not (yield self._save_companion_config(show_info=False)):
                self._companion_enabled.setChecked(was_enabled)
                return
            self._clear_companion_pairing()
            revision = self._companion_revision
            client = getattr(self, "_runtime_client", None)
            profile = self._companion_profile()
            port = int(self._cfg.get("companion_port", 38474))
            result = yield storage_task(
                self, _pairing_task, client, None if client else copy(self._cfg), profile, port, stop.is_set,
            )
            if (not result or self._companion_revision != revision or self._companion_profile() != profile
                    or not self._cfg.get("companion_enabled") or self._cfg.get("companion_port") != port):
                return
            uri, expires, png = result
            if expires <= time.time() * 1000:
                return
        except (CancelledError, OSError, RuntimeError, TypeError, ValueError, KeyError):
            InfoBar.error(
                _tr("SettingsWindow.companion_pair_failed"), "", duration=4000, position=InfoBarPosition.TOP, parent=self,
            )
            return
        finally:
            stop.set()
            self._companion_pending(False)
        self._companion_revision += 1
        self._companion_expires = expires
        self._companion_pairing_uri.setPlainText(uri)
        pixmap = QPixmap()
        if png and pixmap.loadFromData(png, "PNG"):
            # Render each module as a whole number of screen pixels. Retain
            # the four-module quiet zone, including at fractional scale.
            ratio = self._companion_qr.devicePixelRatioF()
            pixels = round(self._companion_qr.width() * ratio)
            side = pixmap.width() * max(1, pixels // pixmap.width())
            pixmap = pixmap.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.FastTransformation)
            pixmap.setDevicePixelRatio(ratio)
            self._companion_qr.setPixmap(pixmap)
        else:
            self._companion_qr.setText(_tr("SettingsWindow.companion_qr_unavailable"))
        self._companion_pairing_box.show()

    def _refresh_companion_devices(self, devices=None):
        if devices is None:
            devices = self._cfg.get("companion_paired_devices", []) if self._cfg else []
        rows = [
            (str(item.get("name") or "Android"), str(item.get("id") or ""), item.get("last_seen_at"))
            for item in devices or [] if isinstance(item, dict)
        ]
        if rows == self._companion_device_rows:
            return
        self._companion_device_rows = rows
        layout = self._companion_devices_layout
        while layout.count():
            widget = layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        parent = self._companion_devices_widget
        if not rows:
            layout.addWidget(setting_hint(_tr("SettingsWindow.companion_no_devices"), parent))
        for name, device_id, timestamp in rows:
            row = QWidget(parent)
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(12)
            details = QVBoxLayout()
            details.setSpacing(3)
            label = BodyLabel(row)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setText(label.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 152))
            label.setToolTip(name)
            label.setAccessibleName(name)
            details.addWidget(label)
            last_seen = None
            if timestamp:
                try:
                    last_seen = datetime.fromtimestamp(int(timestamp) / 1000).strftime("%Y-%m-%d %H:%M")
                except (OSError, OverflowError, TypeError, ValueError):
                    pass
            activity = (
                _tr("SettingsWindow.companion_last", id=device_id[:8], last=last_seen)
                if last_seen else f"{device_id[:8]}  ·  {_tr('SettingsWindow.companion_never')}"
            )
            details.addWidget(setting_hint(activity, row))
            line.addLayout(details, 1)
            revoke = PushButton(FluentIcon.DELETE, _tr("SettingsWindow.companion_revoke"), row)
            revoke.setFixedHeight(36)
            revoke.setAccessibleName(f"{revoke.text()} · {name}")
            revoke.clicked.connect(lambda checked=False, key=device_id, title=name: self._revoke_companion_device(key, title))
            line.addWidget(revoke)
            layout.addWidget(row)

    @config_action
    def _revoke_companion_device(self, device_id: str, name: str = ""):
        if self._companion_busy:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle(_tr("SettingsWindow.companion_revoke"))
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(_tr("SettingsWindow.companion_confirm", name=name or device_id[:8]))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        if dialog.exec() != QMessageBox.StandardButton.Yes:
            return
        self._companion_pending(True)
        stop = Event()
        try:
            client = getattr(self, "_runtime_client", None)
            revoked = yield storage_task(
                self, _revoke_task, client, None if client else copy(self._cfg), device_id, stop.is_set,
            )
        except (CancelledError, OSError, RuntimeError, TypeError, ValueError, KeyError):
            revoked = False
        finally:
            stop.set()
            self._companion_pending(False)
        if not revoked:
            InfoBar.error(
                _tr("SettingsWindow.companion_revoke_failed"), "", duration=4000, position=InfoBarPosition.TOP, parent=self,
            )
            return
        self._companion_revision += 1
        # Update public UI fields only. A fresh probe will read the authoritative
        # snapshot without copying any device credential into a runtime reply.
        self._refresh_companion_devices([
            {"name": title, "id": key, "last_seen_at": seen}
            for title, key, seen in self._companion_device_rows or () if key != device_id
        ])
        self._refresh_companion_service_status()
        signal = getattr(self, "settings_changed", None)
        if signal is not None:
            signal.emit(SavedValues({
                "companion_enabled": bool(self._cfg.get("companion_enabled", False)),
                "companion_port": int(self._cfg.get("companion_port", 38474) or 38474),
            }))
