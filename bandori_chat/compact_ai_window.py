import ctypes
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from typing import NamedTuple

if sys.platform == "win32":
    import ctypes.wintypes

from PySide6.QtCore import QEvent, QEasingCurve, QObject, QPoint, QPropertyAnimation, Qt, QThread, QTimer, Signal, Slot, SIGNAL, SLOT, QRect, QRectF
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPainterPath, QPen, QBrush
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QFrame,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from bandori_llm.llm_manager import (
    LLMStreamWorker,
    NonStreamWorker,
    ResponsesStreamWorker,
    build_system_prompt,
    consume_stream_action_tags,
    current_time_instruction,
    merged_action_tags,
    parse_action_tags,
    strip_action_tags,
    estimate_llm_request_tokens,
)
from bandori_core.emotion_behavior import emotion_tts_rate, infer_emotion_behavior
from bandori_llm.llm_api_compat import chat_completions_api_url, use_responses_api
from bandori_llm.llm_error_hints import format_llm_error_message
from bandori_chat.chat_config_snapshots import (
    CHAT_TOOL_CONFIG_KEYS,
    COMMON_TOOL_CONFIG_KEYS,
    TTS_CONFIG_KEYS,
    memory_extraction_api_config,
    tool_config_snapshot,
    tts_config_snapshot,
)
from bandori_tools.local_tools import reminder_tools_enabled
from bandori_chat.chat_commands import handle_command as _handle_chat_command
from bandori_llm.token_usage import (
    estimate_messages_tokens,
    estimate_untracked_history_usage,
    history_message_query_limit,
    normalize_history_message_limit,
)
from bandori_audio.tts_common import SingleShotTTSCallbacksMixin, TTSStreamText, clean_tts_payload, should_stream_tts_input
from bandori_audio.tts_manager import TTSPlayer, TTSRequestWorker, is_tts_enabled
from bandori_audio.tts_realtime import TTSInput
from chat_window.chat_window_base import ChatWindowMixin
_TTS_AVAILABLE = True

from bandori_core.character_persona_manager import CHARACTER_PERSONA_ACTIVE_KEY, CHARACTER_PERSONA_PRESETS_KEY
from bandori_models.outfit_description_config import OUTFIT_DESCRIPTIONS_KEY, OUTFIT_RECOGNITION_ENABLED_KEY
from bandori_core.database_manager import DatabaseManager
from bandori_core.i18n_manager import tr as _tr
from bandori_core.relationship_memory import (
    GLOBAL_MEMORY_CHARACTER,
    analyze_interaction,
    build_memory_extraction_messages,
    build_relationship_context,
    format_character_status,
    parse_relationship_analysis_response,
    store_extracted_memories,
    user_key_from_config,
)
from bandori_core.action_bus import publish_emotion_behavior, publish_lip_sync
from bandori_core.process_utils import clamp_int
from bandori_ui.ui_helpers import FluentContextTextEdit, is_interrupt_command
from bandori_platform.win32_dwm import apply_windows_11_border_fix

if sys.platform == "darwin":
    import bandori_platform.macos_patch as macos_patch
else:
    macos_patch = None


# Content and receivers belong to the same commit. Workers still receive only their own fields.
_TURN_CONFIG_KEYS = frozenset((
    *CHAT_TOOL_CONFIG_KEYS, *COMMON_TOOL_CONFIG_KEYS, *TTS_CONFIG_KEYS,
    "llm_api_mode", "llm_enable_thinking", "llm_web_search_show_sources", "tts_enabled",
    "emotion_behavior_enabled",
    "llm_compact_history_message_limit", "chat_integration_enabled", "chat_integration_include_context",
    "llm_custom_system_prompt_enabled", "llm_custom_system_prompt", "pov_custom_prompt",
    CHARACTER_PERSONA_ACTIVE_KEY, CHARACTER_PERSONA_PRESETS_KEY,
    "models", "character", "costume", OUTFIT_DESCRIPTIONS_KEY, OUTFIT_RECOGNITION_ENABLED_KEY,
))


class _ScreenAssistant(NamedTuple):
    request: int
    identity: tuple[str, str, int]
    text: str
    tail: int | None
    reused_empty: bool


@dataclass(eq=False, slots=True)
class _ReplyTurn:
    # Keyed by the originating worker (one worker per generation). Only stream buffers change.
    target: tuple[str, str, int]
    config: dict
    user_text: str
    message_id: int
    character_generation: int
    text: str = ""
    reasoning: str = ""
    action_tail: str = ""
    actions: list[str] = field(default_factory=list)
    speech_filter: TTSStreamText | None = None
    emotion_text: str = ""


def _color_from_config(value: str, alpha: int) -> QColor:
    color = QColor(value or "#e4004f")
    if not color.isValid():
        color = QColor("#e4004f")
    color.setAlpha(alpha)
    return color


def _rgba(color: QColor) -> str:
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {color.alpha()})"


def _contrast_text(color: QColor) -> str:
    luminance = (color.red() * 299 + color.green() * 587 + color.blue() * 114) / 1000
    return "#24121a" if luminance > 170 else "#ffffff"


def _opacity_alpha(value) -> int:
    try:
        pct = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        pct = 44
    return max(15, min(100, pct)) * 255 // 100


def _font_size_from_config(value) -> int:
    try:
        size = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        size = 12
    return max(9, min(22, size))


AUTO_HIDE_DEFAULT_SECONDS = 8
AUTO_HIDE_MAX_SECONDS = 600
# An external tool that crashes mid-task never sends done/error; stop waiting
# for it after this long so the window can still hide.
EXTERNAL_TASK_STALE_SECONDS = 600
HOVER_REVEAL_DELAY_MS = 300
AUTO_HIDE_RECHECK_MS = 500
FADE_DURATION_MS = 150
_EXTERNAL_BUSY_STATES = {"thinking", "tool", "stream"}


def _auto_hide_seconds_from_config(value) -> int:
    return clamp_int(value, 1, AUTO_HIDE_MAX_SECONDS, AUTO_HIDE_DEFAULT_SECONDS)


class CompactPromptEdit(FluentContextTextEdit):
    send_requested = Signal()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.send_requested.emit()
            return
        super().keyPressEvent(event)


class CompactSendButton(QPushButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._bg = QColor("#e4004f")
        self._hover_bg = QColor("#f02466")
        self._pressed_bg = QColor("#b8003f")
        self._fg = QColor("#ffffff")

    def set_colors(self, bg: QColor, hover_bg: QColor, pressed_bg: QColor, fg: QColor):
        self._bg = QColor(bg)
        self._hover_bg = QColor(hover_bg)
        self._pressed_bg = QColor(pressed_bg)
        self._fg = QColor(fg)
        self.update()

    def paintEvent(self, event):
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        bg = self._pressed_bg if self.isDown() else self._hover_bg if self.underMouse() else self._bg
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)

        center = rect.center()
        size = max(8.0, min(rect.width(), rect.height()) * 0.32)
        pen = QPen(self._fg, max(2, int(round(size * 0.22))))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(
            int(round(center.x())),
            int(round(center.y() + size * 0.65)),
            int(round(center.x())),
            int(round(center.y() - size * 0.65)),
        )
        painter.drawLine(
            int(round(center.x())),
            int(round(center.y() - size * 0.65)),
            int(round(center.x() - size * 0.48)),
            int(round(center.y() - size * 0.12)),
        )
        painter.drawLine(
            int(round(center.x())),
            int(round(center.y() - size * 0.65)),
            int(round(center.x() + size * 0.48)),
            int(round(center.y() - size * 0.12)),
        )


class CompactAIWindow(ChatWindowMixin, SingleShotTTSCallbacksMixin, QWidget):
    action_triggered = Signal(str)
    history_changed = Signal(dict)

    def __init__(self, character: str, model_manager, config_manager, parent=None):
        super().__init__(parent)
        self._character = character
        self._model_manager = model_manager
        self._cfg = config_manager
        self._db = DatabaseManager()
        self._assign_legacy_chat_history()
        self._worker = None  # The request attached to this view, not necessarily the only pending result.
        self._turns = {}
        self._reply_output_target = None
        self._cancelled_workers = []
        self._close_waiting_for_workers = False
        self._delete_after_close = False
        self._character_generation = 0
        self._memory_workers = {}  # Worker lives until QThread.finished(); None means its business receipt was consumed.
        self._conv_id: int | None = None
        self._chat_user_key = user_key_from_config(self._cfg)
        self.presentation_mode = "manual"
        self._display_token = 0
        self._display_origin = None  # Belongs to the output, not its TTL or a particular composer mode.
        self._bubble_token = None
        self._pending_assistant = None
        self._parked_drafts = {}
        self._draft_origin = None  # Proactive reply's (user, character, conversation), independent of mode.
        self._history = []
        self._last_user_text = ""
        self._stream_output_timer = QTimer(self)
        self._stream_output_timer.setSingleShot(True)
        self._stream_output_timer.setInterval(40)
        self._stream_output_timer.timeout.connect(self._flush_stream_output)
        self._tts_worker = None
        self._tts_input: TTSInput | None = None
        self._tts_generation = 0
        self._tts_target = None
        self._tts_playing_character = ""
        self._tts_player = TTSPlayer(self)
        self._tts_player.mouth_pose_changed.connect(self._on_tts_mouth_pose_changed)
        self._tts_player.playback_finished.connect(self._on_tts_playback_finished)
        self._external_stream_text = ""
        self._clear_timer = QTimer(self)
        self._clear_timer.setSingleShot(True)
        self._clear_timer.timeout.connect(self._clear_external_output)
        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.timeout.connect(self._on_auto_hide_timeout)
        self._hover_reveal_timer = QTimer(self)
        self._hover_reveal_timer.setSingleShot(True)
        self._hover_reveal_timer.setInterval(HOVER_REVEAL_DELAY_MS)
        self._hover_reveal_timer.timeout.connect(self._on_hover_reveal_timeout)
        self._last_activity = time.monotonic()
        self._pet_hovered = False
        self._pointer_inside = False
        self._external_task_active = False
        self._external_task_at = 0.0
        self._fade_anim = None
        self._pet_geo = QRect()
        self._manual_offset = None
        self._dragging = False
        self._drag_start = QPoint()
        self._drag_window_start = QPoint()
        self._geometry_anim = None
        self._output_scroll_needed = False
        self._panel_color = QColor(255, 255, 255, 210)
        self._panel_border_color = QColor(255, 255, 255, 160)
        self._shadow_color = QColor(0, 0, 0, 42)
        self._output = None
        self._input_shell = None
        self._input = None
        self._send_button = None
        self._surface_controller = None
        self._surface_stack_mode = None

        self._init_ui()
        self.refresh_theme()
        self._load_last_conversation()
        self._update_output_height(animated=False)

    def attach_surface_controller(self, controller, stack_mode):
        self._surface_controller = controller
        self._surface_stack_mode = stack_mode
        if controller is None:
            return
        from wayland.types import SurfaceRole

        controller.register_surface(self, SurfaceRole.AI_PANEL, stack_mode=stack_mode)

    def set_surface_stack_mode(self, stack_mode):
        self._surface_stack_mode = stack_mode
        if self._surface_controller is not None:
            self._surface_controller.set_stack_mode(self, stack_mode)

    def _surface_position(self) -> QPoint:
        if self._surface_controller is not None:
            placement = self._surface_controller.placement(self)
            return QPoint(placement.x, placement.y)
        return self.pos()

    def _surface_move(self, x: int, y: int):
        if self._surface_controller is not None:
            self._surface_controller.move(self, int(x), int(y))
        else:
            self.move(int(x), int(y))
        if self.presentation_mode != "manual":
            self.update()

    def _init_ui(self):
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setMinimumSize(260, 96)
        self.resize(320, 108)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(7)

        self._output = FluentContextTextEdit(self)
        self._output.setObjectName("compactOutput")
        self._output.setReadOnly(True)
        self._output.setAcceptRichText(False)
        self._output.setFrameShape(QFrame.Shape.NoFrame)
        self._output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._output.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._output.viewport().installEventFilter(self)
        layout.addWidget(self._output, 1)

        self._input_shell = QFrame(self)
        self._input_shell.setObjectName("compactComposer")
        self._input_shell.installEventFilter(self)
        row = QHBoxLayout(self._input_shell)
        row.setContentsMargins(9, 4, 4, 4)
        row.setSpacing(6)
        layout.addWidget(self._input_shell)

        self._input = CompactPromptEdit(self)
        self._input.setObjectName("compactInput")
        self._input.setAcceptRichText(False)
        self._input.setFrameShape(QFrame.Shape.NoFrame)
        self._input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._input.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._input.setPlaceholderText(_tr("CompactAIWindow.input_placeholder"))
        self._input.send_requested.connect(self.send_message)
        self._input.installEventFilter(self)
        self._input.textChanged.connect(self._draft_activity)
        self._input.textChanged.connect(self._sync_scrollbar_policies)
        row.addWidget(self._input, 1, Qt.AlignmentFlag.AlignVCenter)

        self._send_button = CompactSendButton(self)
        self._send_button.setObjectName("compactSendButton")
        self._send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_button.clicked.connect(self.send_message)
        row.addWidget(self._send_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self._sync_scaled_controls()
        self.installEventFilter(self)

    def refresh_theme(self):
        background_color = ""
        text_color = "#24242a"
        opacity = 44
        if self._cfg:
            background_color = self._cfg.get("compact_ai_window_background_color", "")
            text_color = self._cfg.get("compact_ai_window_text_color", "#24242a")
            opacity = self._cfg.get("compact_ai_window_opacity", 44)
        if not background_color:
            background_color = self._cfg.get("user_avatar_color", "#e4004f") if self._cfg else "#e4004f"
        accent = _color_from_config(
            background_color,
            _opacity_alpha(opacity),
        )
        border = _color_from_config(
            background_color,
            min(230, accent.alpha() + 78),
        )
        hover = QColor(accent)
        hover.setAlpha(min(240, accent.alpha() + 38))
        if not QColor(text_color).isValid():
            text_color = "#24242a"
        radius = self._control_radius()
        button_radius = self._send_button.width() // 2 if self._send_button is not None else 18
        solid_accent = QColor(background_color)
        if not solid_accent.isValid():
            solid_accent = QColor("#e4004f")
        panel = QColor(solid_accent)
        panel.setAlpha(max(92, min(226, accent.alpha() + 56)))
        self._panel_color = panel
        self._panel_border_color = QColor(solid_accent)
        self._panel_border_color.setAlpha(max(86, min(218, accent.alpha() + 72)))
        self._shadow_color = QColor(0, 0, 0, 55 if panel.alpha() > 170 else 38)
        output_bg = QColor(255, 255, 255, 42) if _contrast_text(solid_accent) == "#24121a" else QColor(0, 0, 0, 34)
        input_bg = QColor(255, 255, 255, 56) if _contrast_text(solid_accent) == "#24121a" else QColor(0, 0, 0, 42)
        subtle_border = QColor(255, 255, 255, 86) if _contrast_text(solid_accent) == "#24121a" else QColor(255, 255, 255, 44)
        send_bg = QColor(solid_accent)
        send_bg.setAlpha(236)
        send_hover = QColor(solid_accent)
        send_hover.setAlpha(255)
        send_pressed = QColor(solid_accent.darker(116))
        send_pressed.setAlpha(255)
        send_text = _contrast_text(solid_accent)
        speech = self.presentation_mode != "manual"
        if speech:
            text_color = "#24242a"
            self._panel_color = QColor("#ffffff")
            self._panel_border_color = QColor("#24242a")
            self._shadow_color = QColor(0, 0, 0, 24)
            output_bg = QColor(0, 0, 0, 0)
            input_bg = QColor("#f4f5f7")
            subtle_border = QColor("#d9dde3")
            send_bg, send_hover, send_pressed = QColor("#30343b"), QColor("#505660"), QColor("#202329")
            send_text = "#ffffff"
        self.layout().setContentsMargins(*(22, 18, 22, 36) if speech else (10, 10, 10, 10))
        self._output.document().setDocumentMargin(0 if speech else 4)
        output_border = "none" if speech else f"1px solid {_rgba(subtle_border)}"
        focus_border = "none" if speech else f"1px solid {_rgba(border)}"
        selection = "#cce4ff" if speech else "rgba(255, 255, 255, 96)"
        scroll_handle = "rgba(36, 36, 42, 100)" if speech else "rgba(255, 255, 255, 96)"
        if self._send_button is not None:
            self._send_button.set_colors(send_bg, send_hover, send_pressed, QColor(send_text))

        self.setStyleSheet(f"""
            CompactAIWindow {{
                background: transparent;
                border: none;
            }}
            QTextEdit#compactOutput {{
                background: {_rgba(output_bg)};
                border: {output_border};
                border-radius: {radius}px;
                color: {text_color};
                padding: {"0px" if speech else "8px 10px"};
                font-size: {self._font_size()}px;
                selection-background-color: {selection};
            }}
            QFrame#compactComposer {{
                background: {_rgba(input_bg)};
                border: 1px solid {_rgba(subtle_border)};
                border-radius: {radius}px;
            }}
            QTextEdit#compactInput {{
                background: transparent;
                border: none;
                border-radius: 0px;
                color: {text_color};
                padding: 4px 2px;
                font-size: {self._font_size()}px;
                selection-background-color: {selection};
            }}
            QTextEdit#compactOutput:focus {{
                border: {focus_border};
            }}
            QTextEdit#compactInput:focus {{
                border: none;
            }}
            QPushButton#compactSendButton {{
                background: transparent;
                border: none;
                border-radius: {button_radius}px;
                color: {send_text};
            }}
            QPushButton#compactSendButton:hover {{
                background: transparent;
            }}
            QPushButton#compactSendButton:pressed {{
                background: transparent;
            }}
            QPushButton#compactSendButton:disabled {{
                background: {_rgba(hover)};
                color: rgba(255, 255, 255, 120);
            }}
            QScrollBar:vertical {{
                width: 4px;
                margin: 4px 1px 4px 0;
                background: transparent;
            }}
            QScrollBar::handle:vertical {{
                background: {scroll_handle};
                border-radius: 2px;
            }}
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
        """)
        self.layout().activate()
        if self._input is not None:
            self._sync_scaled_controls()
        self.update()

    def _font_size(self) -> int:
        size = _font_size_from_config(self._cfg.get("compact_ai_window_font_size", 12)) if self._cfg else 12
        return max(16, size) if self.presentation_mode != "manual" else size

    def _control_radius(self) -> int:
        return max(10, min(13, self.width() // 28))

    def _sync_scaled_controls(self):
        row_h = max(self._font_size() + 24, min(48, round(self.width() * 0.12)))
        button_size = max(28, row_h - 8)
        self._input_shell.setFixedHeight(row_h)
        self._input.setFixedHeight(max(26, row_h - 8))
        self._send_button.setFixedSize(button_size, button_size)
        self._update_output_height(animated=False)

    def fit_to_width(self, target_width: int):
        width = max(260, min(440, int(round(target_width))))
        if self.width() != width:
            self.resize(width, self.height())
            self._sync_scaled_controls()
            self.refresh_theme()
        target_height = self._target_window_height()
        if self.height() != target_height:
            self.resize(width, target_height)
            self._update_output_height(animated=False)

    def position_near_pet(self, pet_geo: QRect, target_width: int | None = None, bounds=None):
        self._pet_geo = QRect(pet_geo)
        if self._geometry_anim is not None:
            self._geometry_anim.stop()
            self._geometry_anim = None
        if target_width:
            self.fit_to_width(target_width)
        screen = QApplication.screenAt(pet_geo.center()) or QApplication.primaryScreen()
        screen_geo = screen.availableGeometry() if screen else pet_geo
        margin = 8
        if self._manual_offset is not None:
            x = pet_geo.left() + self._manual_offset.x()
            y = pet_geo.top() + self._manual_offset.y()
            x, y = self._clamp_to_screen(x, y, screen_geo, margin)
            self._surface_move(x, y)
            return
        if bounds:
            left, right, top, _bottom = bounds
            center_x = pet_geo.left() + int(round((left + right) * 0.5))
            gap = max(6, min(14, self.width() // 30))
            y = pet_geo.top() + int(round(top)) - self.height() - gap
        else:
            center_x = pet_geo.center().x()
            y = pet_geo.top() + max(10, min(24, self.height() // 5))
        x = center_x - self.width() // 2
        x, y = self._clamp_to_screen(x, y, screen_geo, margin)
        self._surface_move(x, y)

    def follow_pet_delta(self, dx: int, dy: int, pet_geo: QRect):
        self._pet_geo = QRect(pet_geo)
        if self._geometry_anim is not None:
            self._geometry_anim.stop()
            self._geometry_anim = None
        current = self._surface_position()
        self._surface_move(current.x() + int(dx), current.y() + int(dy))

    def place_near_pet(self, pet_geo: QRect, default_pos: QPoint):
        """Follow the pet, keeping the offset the user dragged the window to."""
        self._pet_geo = QRect(pet_geo)
        if self._dragging:
            # The drag itself owns the position until the button is released.
            return
        screen = QApplication.screenAt(pet_geo.center()) or QApplication.primaryScreen()
        screen_geo = screen.availableGeometry() if screen else pet_geo
        desired = default_pos if self._manual_offset is None else pet_geo.topLeft() + self._manual_offset
        x, y = self._clamp_to_screen(desired.x(), desired.y(), screen_geo, 8)
        self._surface_move(x, y)

    def reset_position_offset(self):
        self._manual_offset = None

    def auto_hide_enabled(self) -> bool:
        if self.presentation_mode != "manual":
            return self.presentation_mode == "ephemeral_reply"
        return bool(
            self._cfg
            and self._cfg.get("compact_ai_window_enabled", False)
            and self._cfg.get("compact_ai_window_auto_hide", False)
        )

    def _hover_reveal_enabled(self) -> bool:
        return self.auto_hide_enabled() and bool(self._cfg.get("compact_ai_window_show_on_hover", True))

    def _auto_hide_delay_seconds(self) -> int:
        value = self._cfg.get("compact_ai_window_auto_hide_seconds", AUTO_HIDE_DEFAULT_SECONDS) if self._cfg else None
        delay = _auto_hide_seconds_from_config(value)
        return max(12, delay) if self.presentation_mode == "ephemeral_reply" else delay

    def _show_composer(self, mode):
        if self.presentation_mode == "passive_bubble":
            key = self._display_origin
            if key is None or key != self._current_draft_context():
                self._end_temporary()
                return
            entry = self._pending_assistant
            if self.isVisible() and (entry is None or not entry.reused_empty):
                self._restore_parked_draft(key, allow_unfilled=True)
        elif self._draft_origin is not None:
            self._keep_owned_draft(self._current_draft_context())
        self._bubble_token = None
        self._stop_fade()
        self.setWindowOpacity(1)
        self.presentation_mode = mode
        self._input_shell.show()
        self.setMinimumHeight(96)
        self.refresh_theme()

    def apply_compact_setting(self, enabled):
        if enabled:
            if self.presentation_mode != "manual":
                self._show_composer("manual")
            if not self.auto_hide_enabled():
                self.show()
        elif self.presentation_mode == "manual":
            if self.isVisible() and (self._input.toPlainText() or self._worker or self._pending_assistant):
                self._show_composer("ephemeral_reply")
            else:
                self.hide()

    def reveal(self):
        """Show the window (fading in) and restart the idle countdown."""
        if self.presentation_mode == "passive_bubble" and self._cfg.get("compact_ai_window_enabled"):
            self._show_composer("manual")
        if not self.isVisible():
            if self.auto_hide_enabled() and self._fade_supported():
                self.setWindowOpacity(0.0)
            self.show()
        self._fade_to(1.0)
        self.note_activity()

    def conceal(self):
        """Fade out and hide; the text and dragged position are kept."""
        self._auto_hide_timer.stop()
        self._hover_reveal_timer.stop()
        if self.isVisible():
            self._fade_to(0.0, self._finish_conceal)

    def _finish_conceal(self):
        if self.presentation_mode != "manual":
            self._end_temporary()
            return
        self._fade_anim = None
        self._pending_assistant = None
        self.hide()
        self.setWindowOpacity(1.0)

    def note_activity(self):
        self._last_activity = time.monotonic()
        if self.auto_hide_enabled() and self.isVisible():
            self._auto_hide_timer.start(self._auto_hide_delay_seconds() * 1000)
        else:
            self._auto_hide_timer.stop()

    def apply_auto_hide_setting(self):
        """Re-read the auto-hide setting after the settings page applied it."""
        if not self._hover_reveal_enabled():
            self._hover_reveal_timer.stop()
        if self.auto_hide_enabled():
            self.note_activity()
        else:
            self._auto_hide_timer.stop()
            self._stop_fade()
            self.setWindowOpacity(1.0)

    def set_pet_hovered(self, hovered: bool, reveal: bool = True):
        self._pet_hovered = bool(hovered)
        if self._pet_hovered:
            if reveal and self._hover_reveal_enabled():
                self._hover_reveal_timer.start()
        else:
            self._hover_reveal_timer.stop()
            self.note_activity()

    def _on_hover_reveal_timeout(self):
        if self._pet_hovered and self._hover_reveal_enabled():
            self.reveal()

    def _external_task_running(self) -> bool:
        if not self._external_task_active:
            return False
        if time.monotonic() - self._external_task_at >= EXTERNAL_TASK_STALE_SECONDS:
            self._external_task_active = False
            return False
        return True

    def _tts_speaking(self) -> bool:
        # A failed TTS request leaves _tts_playing_character set, so look at the
        # request and the player instead of that marker.
        return self._tts_worker is not None or not self._tts_player.is_idle()

    def _should_stay_visible(self) -> bool:
        if self._input is not None and (self._input.hasFocus() or self._input.toPlainText().strip()):
            return True
        return (
            self._pointer_inside
            or self._dragging
            or self._pet_hovered
            or self._worker is not None
            or self._tts_speaking()
            or self._external_task_running()
        )

    def _on_auto_hide_timeout(self):
        if not self.auto_hide_enabled() or not self.isVisible():
            return
        if self._should_stay_visible():
            # Time spent busy counts as activity: hide only after a full idle delay.
            self._last_activity = time.monotonic()
            self._auto_hide_timer.start(AUTO_HIDE_RECHECK_MS)
            return
        remaining = self._auto_hide_delay_seconds() - (time.monotonic() - self._last_activity)
        if remaining > 0:
            self._auto_hide_timer.start(max(1, int(remaining * 1000)))
            return
        self.conceal()

    def _fade_supported(self) -> bool:
        return not (self._surface_controller is not None and self._surface_controller.native_wayland)

    def _stop_fade(self):
        if self._fade_anim is not None:
            # stop() does not emit finished, so a cancelled fade-out never hides.
            anim = self._fade_anim
            self._fade_anim = None
            anim.stop()
            anim.deleteLater()

    def _fade_to(self, target: float, on_done=None):
        self._stop_fade()
        if not self._fade_supported() or self.windowOpacity() == target:
            self.setWindowOpacity(target)
            if on_done is not None:
                on_done()
            return
        anim = QPropertyAnimation(self, b"windowOpacity", self)
        anim.setDuration(FADE_DURATION_MS)
        anim.setStartValue(self.windowOpacity())
        anim.setEndValue(target)
        anim.finished.connect(self._stop_fade)
        if on_done is not None:
            anim.finished.connect(on_done)
        self._fade_anim = anim
        anim.start()

    def _base_output_height(self) -> int:
        return self._input_shell.height() if self._input_shell.height() > 0 else max(36, self._font_size() + 24)

    def _max_output_height(self) -> int:
        return max(self._base_output_height(), min(240, int(round(self.width() * 0.78))))

    def _target_output_height(self) -> int:
        text = self._output.toPlainText().strip()
        if not text:
            self._output_scroll_needed = False
            return self._base_output_height()
        doc = self._output.document()
        doc.setTextWidth(max(1, self._output.viewport().width()))
        content_height = int(round(doc.size().height())) + 18
        max_height = self._max_output_height()
        self._output_scroll_needed = content_height > max_height
        return max(self._base_output_height(), min(max_height, content_height))

    def _target_window_height(self) -> int:
        margins = self.layout().contentsMargins()
        spacing = self.layout().spacing()
        composer = 0 if self._input_shell.isHidden() else self._input_shell.height() + spacing
        return self._target_output_height() + composer + margins.top() + margins.bottom()

    def _set_output_text(self, text: str, animated: bool = True, *, origin=None, reply_target=None):
        self._clear_timer.stop()
        self._display_token += 1
        self._bubble_token = None
        self._display_origin = origin
        self._reply_output_target = reply_target
        if not self._input.toPlainText():
            self._draft_origin = None
        self._output.setPlainText(text)
        self._update_output_height(animated=animated)

    def _update_output_height(self, animated: bool = True):
        if self._output is None or self._input is None:
            return
        output_height = self._target_output_height()
        self._output.setFixedHeight(output_height)
        self._sync_scrollbar_policies()
        target_height = self._target_window_height()
        if self.height() == target_height:
            return
        old_geo = self.geometry()
        target_geo = QRect(old_geo.x(), old_geo.y(), old_geo.width(), target_height)
        if self._manual_offset is not None and not self._pet_geo.isNull():
            self._manual_offset = target_geo.topLeft() - self._pet_geo.topLeft()
        if not animated or not self.isVisible():
            self.resize(target_geo.size())
            self._surface_move(target_geo.x(), target_geo.y())
            return
        if self._surface_controller is not None and self._surface_controller.native_wayland:
            self.resize(target_geo.size())
            self._surface_move(target_geo.x(), target_geo.y())
            return
        if self._geometry_anim is not None:
            self._geometry_anim.stop()
        self._geometry_anim = QPropertyAnimation(self, b"geometry", self)
        self._geometry_anim.setDuration(150)
        self._geometry_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._geometry_anim.setStartValue(old_geo)
        self._geometry_anim.setEndValue(target_geo)
        self._geometry_anim.start()

    def _sync_scrollbar_policies(self):
        if self._output is None or self._input is None:
            return
        self._set_vertical_scrollbar_policy(
            self._output,
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if self._output_scroll_needed else Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self._set_vertical_scrollbar_policy(
            self._input,
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if self._text_edit_needs_vertical_scrollbar(self._input)
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )

    def _set_vertical_scrollbar_policy(self, edit: QTextEdit, policy: Qt.ScrollBarPolicy):
        if edit.verticalScrollBarPolicy() != policy:
            edit.setVerticalScrollBarPolicy(policy)

    def _text_edit_needs_vertical_scrollbar(self, edit: QTextEdit) -> bool:
        if not edit.toPlainText():
            return False
        doc = edit.document()
        doc.setTextWidth(max(1, edit.viewport().width()))
        return doc.size().height() > edit.viewport().height() + 8

    def _clamp_to_screen(self, x: int, y: int, screen_geo: QRect, margin: int) -> tuple[int, int]:
        x = max(screen_geo.left() + margin, min(x, screen_geo.right() - self.width() - margin))
        y = max(screen_geo.top() + margin, min(y, screen_geo.bottom() - self.height() - margin))
        return x, y

    def _drag_targets(self) -> tuple[QObject, ...]:
        targets = [self]
        if self._input_shell is not None:
            targets.append(self._input_shell)
        return tuple(targets)

    def _begin_drag(self, global_pos: QPoint):
        if self._geometry_anim is not None:
            self._geometry_anim.stop()
            self._geometry_anim = None
        self._dragging = True
        self._drag_start = global_pos
        self._drag_window_start = self._surface_position()

    def _update_drag(self, global_pos: QPoint):
        delta = global_pos - self._drag_start
        target = self._drag_window_start + delta
        self._surface_move(target.x(), target.y())
        if not self._pet_geo.isNull():
            self._manual_offset = self._surface_position() - self._pet_geo.topLeft()

    def _end_drag(self):
        self._dragging = False
        if not self._pet_geo.isNull():
            self._manual_offset = self._surface_position() - self._pet_geo.topLeft()

    def _drag_global_position(self, event) -> QPoint:
        if self._surface_controller is not None:
            return self._surface_controller.global_from_local(
                self,
                event.position().toPoint(),
            )
        return event.globalPosition().toPoint()

    def eventFilter(self, obj, event):
        if self.presentation_mode != "manual" and event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self._end_temporary()
            return True
        if (self.presentation_mode == "passive_bubble" and event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton and not self._output.textCursor().hasSelection()):
            self._open_bubble_reply()
            return True
        if self.presentation_mode == "passive_bubble" and obj is self._output.viewport():
            return False  # Preserve selection rather than dragging the pet's temporary bubble.
        if obj in self._drag_targets():
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                if (
                    self._surface_controller is not None
                    and self._surface_controller.begin_drag(
                        self,
                        event.position().toPoint(),
                    )
                ):
                    return True
                self._begin_drag(self._drag_global_position(event))
                return True
            if event.type() == QEvent.Type.MouseMove and self._dragging:
                self._update_drag(self._drag_global_position(event))
                return True
            if event.type() == QEvent.Type.MouseButtonRelease and self._dragging:
                self._end_drag()
                return True
        return super().eventFilter(obj, event)

    def _speech_path(self):
        left, top, right, bottom = 6.0, 5.0, self.width() - 6.0, self.height() - 23.0
        radius = min(28.0, (bottom - top) / 2)
        tail = (self._pet_geo.center().x() - self._surface_position().x()
                if not self._pet_geo.isNull() else self.width() * 0.62)
        tail = max(left + radius + 18, min(right - radius - 18, tail))
        path = QPainterPath()
        path.moveTo(left + radius, top + 2)
        path.cubicTo(left + self.width() * 0.35, top - 2, right - radius, top, right - 8, top + radius * 0.7)
        path.cubicTo(right + 1, top + radius, right + 1, bottom - radius * 0.6, right - 9, bottom - 8)
        path.cubicTo(right - 18, bottom + 1, tail + 26, bottom + 1, tail + 14, bottom)
        path.lineTo(tail, self.height() - 6)
        path.lineTo(tail - 11, bottom - 1)
        path.cubicTo(left + radius, bottom + 3, left - 1, bottom - 3, left, top + radius)
        path.cubicTo(left, top + 8, left + 8, top + 3, left + radius, top + 2)
        path.closeSubpath()
        return path

    def paintEvent(self, event):
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        speech = self.presentation_mode != "manual"
        if speech:
            path = self._speech_path()
        else:
            path = QPainterPath()
            path.addRoundedRect(QRectF(self.rect()).adjusted(4, 4, -4, -4), 16, 16)
        painter.translate(0, 3)
        painter.fillPath(path, QBrush(self._shadow_color))
        painter.translate(0, -3)
        painter.fillPath(path, QBrush(self._panel_color))
        painter.setPen(QPen(self._panel_border_color, 1.8 if speech else 1))
        painter.drawPath(path)

    def enterEvent(self, event):
        self._pointer_inside = True
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._pointer_inside = False
        self.note_activity()
        if self._bubble_token is not None:
            self._arm_bubble_timer(self._bubble_token)
        super().leaveEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self.presentation_mode == "manual":
            self._sync_manual_draft()
        elif self._draft_origin is not None:
            self._keep_owned_draft(self._current_draft_context())
        self._apply_windows_frameless_fix()
        if macos_patch is not None:
            QTimer.singleShot(0, lambda: macos_patch.apply_floating_tool_window_polish(self, join_all_spaces=True))
        if self._surface_controller is not None and self._surface_controller.native_wayland:
            from PySide6.QtGui import QRegion

            self._surface_controller.set_input_region(self, QRegion(self.rect()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._surface_controller is not None and self._surface_controller.native_wayland:
            self._surface_controller.resize(self, event.size().width(), event.size().height())
            from PySide6.QtGui import QRegion

            self._surface_controller.set_input_region(self, QRegion(self.rect()))

    def nativeEvent(self, event_type, message):
        if os.name == "nt":
            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == 0x0083:
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(event_type, message)

    def _apply_windows_frameless_fix(self):
        hwnd = int(self.winId())
        apply_windows_11_border_fix(hwnd)

    def set_character(self, character: str):
        if character == self._character:
            return
        if self.presentation_mode != "manual":
            self._end_temporary()
        elif self._draft_origin is not None:
            self._park_composer_draft(self._draft_origin)
        self._pending_assistant = None
        self._reset_tts()
        # Switching back must not revive an earlier character's pending memory writes.
        self._character_generation += 1
        self._character = character
        self._conv_id = None
        self._history.clear()
        self._stream_output_timer.stop()
        self._external_stream_text = ""
        self._set_output_text("", animated=False)
        self._load_last_conversation()
        if self.isVisible() and self.presentation_mode == "manual":
            self._sync_manual_draft()

    def _load_last_conversation(self):
        last = self._db.get_last_conversation(self._character, self._chat_user_key)
        self._load_conversation(last["id"] if last else None)

    def _load_conversation(self, conversation):
        self._conv_id = conversation
        self._history = []
        self._bind_reply_view((self._chat_user_key, self._character, conversation))
        if conversation is None:
            return
        history_limit = normalize_history_message_limit(
            self._cfg.get("llm_compact_history_message_limit", 12),
            12,
        )
        query_limit = history_message_query_limit(history_limit, 12)
        messages = self._db.get_messages(conversation, limit=query_limit)
        for message in messages:
            role = message.get("role", "")
            if role not in {"user", "assistant"}:
                continue
            content = str(message.get("content", "") or "").strip()
            if content:
                self._history.append({"role": role, "content": content})

    def _pending_worker_for(self, target):
        return next((w for w, turn in self._turns.items() if turn.target == target), None)

    def _bind_reply_view(self, target):
        # Detach presentation, not persistence. A returning view may reattach its own generation.
        active = self._pending_worker_for(target)
        if active is not self._worker:
            previous = self._turns.get(self._worker)
            if previous is not None:
                previous.speech_filter = None
            self._stream_output_timer.stop()
            self._worker = active
            self._set_busy(active is not None)
        if self._tts_target is not None and self._tts_target != target:
            self._reset_tts()
        if self._reply_output_target is not None and self._reply_output_target != target:
            self._set_output_text("")
            self._last_user_text = ""


    def _ensure_conversation(self) -> int:
        if self._conv_id is None:
            self._conv_id = self._db.create_conversation(
                self._character,
                _tr("CompactAIWindow.history_title", default="悬浮窗聊天"),
                self._chat_user_key,
            )
        return self._conv_id

    def screen_busy(self, *, protect_draft=True):
        return bool(self._worker or self._dragging or self._tts_speaking() or self._external_task_running()
                    or (protect_draft and self._input.toPlainText().strip())
                    or (self.isVisible() and self.isActiveWindow() and self._input.hasFocus()))

    def _draft_activity(self):
        if self._input.toPlainText():
            if self._draft_origin is None and self.presentation_mode != "passive_bubble":
                self._draft_origin = self._display_origin
                if self._draft_origin is None and self.presentation_mode == "ephemeral_reply":
                    self._draft_origin = self._chat_user_key, self._character, self._conv_id
            self._bubble_token = None
            self._stop_fade()
            self.setWindowOpacity(1)
        self.note_activity()

    def _arm_bubble_timer(self, token):
        self._bubble_timer_generation = getattr(self, "_bubble_timer_generation", 0) + 1
        generation = self._bubble_timer_generation
        QTimer.singleShot(18_000, self, lambda: self._expire_bubble(token, generation))

    def _expire_bubble(self, token, generation):
        if token != self._bubble_token or generation != self._bubble_timer_generation:
            return
        if self.presentation_mode == "manual" and self.screen_busy():
            self._bubble_token = None
            return
        if self._pointer_inside or self._output.textCursor().hasSelection():
            self._arm_bubble_timer(token)
        elif self.presentation_mode == "passive_bubble":
            self._end_temporary()
        else:
            self._pending_assistant = None
            self._set_output_text("")
            self.note_activity()

    def _end_temporary(self):
        if self.presentation_mode == "ephemeral_reply":
            self._park_composer_draft(self._draft_origin or (self._chat_user_key, self._character, self._conv_id))
        self._stop_fade()
        self.hide()
        self.setWindowOpacity(1)
        self._auto_hide_timer.stop()
        self.presentation_mode = "manual"
        self._pending_assistant = None
        self._input_shell.show()
        self.setMinimumHeight(96)
        self.refresh_theme()
        self._set_output_text("", animated=False)

    def _park_composer_draft(self, key):
        text = self._input.toPlainText()
        if text:
            entry = self._pending_assistant
            unfilled = entry is not None and entry.identity == key and entry.tail is None
            self._parked_drafts[key] = text, unfilled
        self._clear_composer()

    def _clear_composer(self):
        self._draft_origin = None
        self._input.clear()

    def _current_draft_context(self):
        return self._draft_authority(CHAT_TOOL_CONFIG_KEYS)[0]

    def _draft_authority(self, keys):
        # Settings can commit a different user or receiver before the owner sees IPC.
        try:
            saved = self._cfg.saved_values(keys)
            user = user_key_from_config(saved)
            last = self._db.get_last_conversation(self._character, user)
            if last:
                return (user, self._character, last["id"]), saved
            entry = self._pending_assistant
            if (entry is not None and entry.tail is None and entry.identity[:2] == (user, self._character)
                    and self._db.is_current_empty_conversation(entry.identity[2], self._character, user)):
                return entry.identity, saved  # Send must still pass the atomic history repair.
            return (user, self._character, None), saved
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, sqlite3.Error):
            return None, None

    def _keep_owned_draft(self, current):
        origin = self._draft_origin
        valid = origin is None or origin == current == (self._chat_user_key, self._character, self._conv_id)
        if not valid:
            self._park_composer_draft(origin)
            self._pending_assistant = None
        if self._display_origin is not None and self._display_origin != current:
            self._set_output_text("")
            self._pending_assistant = None
        return valid

    def _restore_parked_draft(self, key, *, allow_unfilled):
        draft = self._parked_drafts.get(key)
        if draft is not None and (allow_unfilled or not draft[1]):
            del self._parked_drafts[key]
            self._draft_origin = key
            self._input.setPlainText(draft[0])

    def _sync_manual_draft(self):
        if (self._display_origin is None and self._draft_origin is None and not self._parked_drafts
                and not self._turns and self._tts_target is None and self._reply_output_target is None):
            return
        current = self._current_draft_context()
        self._keep_owned_draft(current)
        if current is None:
            self._bind_reply_view(None)
            return
        user, _, conversation = current
        if current != (self._chat_user_key, self._character, self._conv_id):
            self._chat_user_key = user
            try:
                self._load_conversation(conversation)
            except sqlite3.Error:
                return
        else:
            self._bind_reply_view(current)
        if not self._input.toPlainText():
            self._restore_parked_draft(current, allow_unfilled=False)

    def _open_bubble_reply(self):
        entry = self._pending_assistant
        if entry is not None and entry.reused_empty and not self._save_pending_assistant(entry):
            # Don't release a parked draft before its exact conversation has been claimed.
            return
        self._show_composer("manual" if self._cfg.get("compact_ai_window_enabled") else "ephemeral_reply")
        self.activateWindow()
        self._input.setFocus(Qt.FocusReason.MouseFocusReason)
        self.note_activity()

    def invalidate_screen_history(self):
        if self._chat_user_key != user_key_from_config(self._cfg):
            self._bind_reply_view(None)
        if self.presentation_mode != "manual":
            self._end_temporary()
        elif self._display_origin is not None:
            self._set_output_text("")
        if self._pending_assistant is not None and self._draft_origin == self._pending_assistant.identity:
            self._park_composer_draft(self._draft_origin)
        self._pending_assistant = None
        if self.isVisible() and self.presentation_mode == "manual":
            self._sync_manual_draft()

    def present_screen(self, ctx, text, position):
        if self.screen_busy() or user_key_from_config(self._cfg) != ctx["user_key"] or self._character != ctx["character"]:
            return "changed"
        self._chat_user_key = ctx["user_key"]
        self._load_last_conversation()
        if self._conv_id != ctx["conv_id"]:
            return "changed"
        # Allocate the conversation before presentation so even a failed message write
        # has an unambiguous destination for the single repair on reply.
        reused_empty = False
        if self._conv_id is None:
            # Normal history deliberately excludes empty conversations. Only a
            # parked draft from an unfilled first bubble can claim one again.
            for (user, char, candidate), (_, unfilled) in reversed(self._parked_drafts.items()):
                if unfilled and (user, char) == (self._chat_user_key, self._character):
                    if self._db.is_current_empty_conversation(candidate, char, user):
                        self._conv_id = candidate
                        reused_empty = True
                    else:
                        del self._parked_drafts[user, char, candidate]
                    break
        conv = self._ensure_conversation()
        last = self._db.get_messages(conv, limit=1) if not reused_empty else None
        tail = last[-1]["id"] if last else None
        if time.monotonic() >= ctx["deadline"]:
            return "timeout"
        if not self.isVisible() or not self._cfg.get("compact_ai_window_enabled"):
            self.presentation_mode = "passive_bubble"
            self._input_shell.hide()
            self.setMinimumHeight(0)
            self.refresh_theme()
        entry = _ScreenAssistant(ctx["request"], (ctx["user_key"], ctx["character"], conv), text, tail, reused_empty)
        self._set_output_text(text, animated=False, origin=entry.identity)
        position()
        self._stop_fade()
        self.setWindowOpacity(1)
        self.show()
        if not self.isVisible():
            return "presentation_failed"
        self._auto_hide_timer.stop()
        self._bubble_token = self._display_token
        self._arm_bubble_timer(self._bubble_token)
        self._pending_assistant = entry
        if self._save_pending_assistant(entry):
            return "presented"
        # Only a still-pending, repairable line counts as a visible presentation.
        return "history_failed" if self._pending_assistant is entry else "changed"

    def _discard_conflicting_assistant(self, entry):
        self._pending_assistant = None
        if self._display_origin == entry.identity:
            self.invalidate_screen_history()
        if entry.reused_empty:
            self._parked_drafts.pop(entry.identity, None)
        self._load_last_conversation()

    def _save_pending_assistant(self, entry):
        user, char, conv = entry.identity
        try:
            if not self._db.add_screen_assistant(conv, char, user, entry.tail, entry.text,
                                                 require_current_empty=entry.reused_empty):
                self._discard_conflicting_assistant(entry)
                return False
        except Exception:
            return False
        self._pending_assistant = None
        self._history.append({"role": "assistant", "content": entry.text})
        self.history_changed.emit(dict(user_key=user, character=char, conv_id=conv))
        return True

    def _repair_before_reply(self):
        entry = self._pending_assistant
        if entry is None:
            return True
        _, _, conv = entry.identity
        try:
            last = self._db.get_last_conversation(self._character, self._chat_user_key)
            if (entry.identity != (self._chat_user_key, self._character, self._conv_id)
                    or (last is not None and last["id"] != conv)):
                self._discard_conflicting_assistant(entry)
            elif self._save_pending_assistant(entry):
                return True
        except Exception:
            pass
        self._input.setPlaceholderText(_tr("ScreenRound.reply_failed", "未发送：前文未能同步，草稿已保留。"))
        self._input.setToolTip(self._input.placeholderText())
        self._set_output_text(self._input.placeholderText())
        return False

    def apply_ai_event(self, event: dict):
        if not isinstance(event, dict):
            return
        self._clear_timer.stop()
        state = str(event.get("state", "stream") or "stream").strip().lower()
        self._external_task_active = state in _EXTERNAL_BUSY_STATES
        self._external_task_at = time.monotonic()
        self.note_activity()
        if state in {"idle", "clear"}:
            self._external_stream_text = ""
            self._set_output_text("")
            return

        text = str(event.get("text", "") or "")
        title = str(event.get("title", "") or "")
        source = str(event.get("source", "") or "")
        mode = str(event.get("mode", "") or "").strip().lower()
        if not mode:
            mode = "append" if state == "stream" else "replace"

        raw_text_mode = mode.endswith("_raw")
        normalized_mode = mode.removesuffix("_raw")

        line = (
            text
            if raw_text_mode
            else self._format_ai_event_text(state, title, text, source, event.get("progress"))
        )
        if normalized_mode == "append":
            if line:
                chunk = text if self._external_stream_text and not raw_text_mode else line
                self._external_stream_text = (self._external_stream_text + chunk)[-4000:]
            output = self._external_stream_text
        else:
            self._external_stream_text = line
            output = line

        self._set_output_text(output or self._state_label(state))
        self._scroll_output_to_bottom()

        ttl_ms = event.get("ttl_ms")
        if ttl_ms is None and state == "done":
            ttl_ms = 4500
        try:
            ttl_ms = int(ttl_ms)
        except (TypeError, ValueError):
            ttl_ms = 0
        if ttl_ms > 0:
            self._clear_timer.start(ttl_ms)

    def _clear_external_output(self):
        self._external_stream_text = ""
        self._set_output_text("")

    def _format_ai_event_text(self, state: str, title: str, text: str, source: str, progress) -> str:
        prefix = title or self._state_label(state)
        if source:
            prefix = f"{source}: {prefix}" if prefix else source
        progress_text = self._format_progress(progress)
        if progress_text:
            prefix = f"{prefix} {progress_text}" if prefix else progress_text
        if text and prefix:
            return f"{prefix}\n{text}"
        return text or prefix

    def _format_progress(self, progress) -> str:
        try:
            value = float(progress)
        except (TypeError, ValueError):
            return ""
        if value <= 1:
            value *= 100
        value = max(0, min(100, int(round(value))))
        return f"{value}%"

    def _state_label(self, state: str) -> str:
        labels = {
            "thinking": _tr("CompactAIWindow.state_thinking"),
            "tool": _tr("CompactAIWindow.state_tool"),
            "stream": _tr("CompactAIWindow.state_stream"),
            "error": _tr("CompactAIWindow.state_error"),
            "done": _tr("CompactAIWindow.state_done"),
        }
        return labels.get(state, state or "...")

    def send_message(self):
        text = self._input.toPlainText().strip()
        if not text:
            return
        config = self._cfg
        if self._draft_origin is not None:
            current, config = self._draft_authority(_TURN_CONFIG_KEYS)
            if not self._keep_owned_draft(current):
                return
            if user_key_from_config(self._cfg) != self._draft_origin[0]:
                return  # Local commands act on the live user's settings and memory.
        if is_interrupt_command(text):
            self._interrupt_generation()
            return
        if text.lower() == "@clear":
            self._pending_assistant = None
            self._clear_composer()
            self._clear_timer.stop()
            self._external_stream_text = ""
            turn = self._turns.get(self._worker)
            if turn is not None:
                turn.text = turn.reasoning = turn.action_tail = ""
                turn.actions.clear()
            self._stream_output_timer.stop()
            self._set_output_text("")
            return
        if self._cfg and self._draft_origin is None and self._worker is None:
            self._cfg.load()
            next_user_key = user_key_from_config(self._cfg)
            if next_user_key != self._chat_user_key:
                if self.presentation_mode == "ephemeral_reply":
                    self._end_temporary()
                    return  # The draft belongs to the previous identity.
                self._chat_user_key = next_user_key
                self._load_last_conversation()
        target = (self._chat_user_key, self._character, self._conv_id)
        if self._worker is not None or self._pending_worker_for(target) is not None:
            self._input.setPlaceholderText(_tr("CompactAIWindow.input_busy_stop", default="正在回复，输入 @stop 或 @停止 中断"))
            return
        if self._handle_local_memory_command(text):
            return
        api_url = config.get("llm_api_url", "") if config else ""
        api_key = config.get("llm_api_key", "") if config else ""
        model_id = config.get("llm_model_id", "") if config else ""
        if not api_url or not api_key or not model_id:
            self._set_output_text(_tr("CompactAIWindow.llm_not_configured"))
            return
        if not self._repair_before_reply():
            return

        self._bubble_token = None
        self._clear_composer()
        if self.presentation_mode == "ephemeral_reply":
            self._input.clearFocus()
        self._reset_tts()
        if config is self._cfg:
            config = {key: config.get(key) for key in _TURN_CONFIG_KEYS}
        conv_id = self._ensure_conversation()
        message_id = self._db.add_message(conv_id, "user", text)
        turn = _ReplyTurn((self._chat_user_key, self._character, conv_id), config, text, message_id,
                          self._character_generation)
        self._history.append({"role": "user", "content": text})
        history_limit = normalize_history_message_limit(
            config.get("llm_compact_history_message_limit", 12),
            12,
        )
        if history_limit:
            self._history = self._history[-history_limit:]
        self._last_user_text = text
        self._stream_output_timer.stop()
        self._set_output_text("...", reply_target=turn.target)
        self._set_busy(True)

        messages = self._build_messages(config)
        enable_thinking = config.get("llm_enable_thinking")
        tool_config = tool_config_snapshot(
            config,
            include_chat_keys=True,
            latest_user_text=text,
        )
        web_search = bool(config.get("llm_web_search_enabled", False))
        show_sources = bool(config.get("llm_web_search_show_sources", True))
        if use_responses_api(config, api_url):
            self._worker = ResponsesStreamWorker(
                api_url,
                api_key,
                model_id,
                messages,
                enable_thinking,
                web_search,
                self,
                show_search_sources=show_sources,
                tool_config=tool_config,
            )
        else:
            self._worker = LLMStreamWorker(
                api_url,
                api_key,
                model_id,
                messages,
                enable_thinking,
                self,
                web_search=web_search,
                show_search_sources=show_sources,
                tool_config=tool_config,
            )
        self._turns[self._worker] = turn
        self._worker.chunk_received.connect(self._on_chunk_received, Qt.ConnectionType.QueuedConnection)
        self._worker.finished.connect(self._on_response_finished, Qt.ConnectionType.QueuedConnection)
        self._worker.error.connect(self._on_response_error, Qt.ConnectionType.QueuedConnection)
        self._worker.start()

    def _build_messages(self, config=None) -> list[dict]:
        if config is None:
            config = self._cfg  # Standalone estimates use the current window settings.
        system_prompt = build_system_prompt(self._character, config)
        dynamic_context = build_relationship_context(
            self._db,
            self._character,
            user_key_from_config(config),
            str(config.get("user_name", "") or "").strip(),
        )
        if config.get("chat_integration_enabled", False) and config.get("chat_integration_include_context", True):
            external_context = self._db.external_chat_context_text()
            if external_context:
                dynamic_context += "\n\n" + external_context
        messages = [{"role": "system", "content": system_prompt}]
        history_limit = normalize_history_message_limit(
            config.get("llm_compact_history_message_limit", 12),
            12,
        )
        query_limit = history_message_query_limit(history_limit, 12)
        if self._conv_id:
            history = [
                {
                    "role": message.get("role", ""),
                    "content": str(message.get("content", "") or ""),
                }
                for message in self._db.get_messages(
                    self._conv_id,
                    limit=query_limit,
                )
                if message.get("role") in {"user", "assistant"}
            ]
        else:
            cached_history = (
                self._history
                if history_limit == 0
                else self._history[-history_limit:]
            )
            history = [dict(item) for item in cached_history]
        messages.extend(history)
        dynamic_context += f"\n\n【后置提示词】\n{current_time_instruction()}"
        self._append_dynamic_context_to_last_user(messages, dynamic_context)
        return messages

    def _current_token_usage_stats(self) -> dict:
        stats = self._db.get_conversation_token_usage(self._conv_id)
        history = self._db.get_messages(self._conv_id) if self._conv_id else []
        messages = self._build_messages()
        tool_config = tool_config_snapshot(
            self._cfg,
            include_chat_keys=True,
            latest_user_text=self._last_user_text,
        )
        api_url = self._cfg.get("llm_api_url", "") if self._cfg else ""
        web_search = bool(self._cfg.get("llm_web_search_enabled", False)) if self._cfg else False
        web_fetch = bool(self._cfg.get("llm_web_fetch_enabled", False)) if self._cfg else False
        use_reminder_tools = reminder_tools_enabled(tool_config)
        responses_api = (
            self._use_responses_api(api_url)
            and not web_search
            and not web_fetch
            and not use_reminder_tools
        )
        next_input_tokens = estimate_llm_request_tokens(
            messages,
            web_search=web_search,
            show_search_sources=bool(
                self._cfg.get("llm_web_search_show_sources", True)
            ) if self._cfg else True,
            tool_config=tool_config,
            responses_api=responses_api,
        )
        stats["next_input_tokens"] = next_input_tokens
        current_history_limit = normalize_history_message_limit(
            self._cfg.get("llm_compact_history_message_limit", 12),
            12,
        )
        current_history = (
            history
            if current_history_limit == 0
            else history[-current_history_limit:]
        )
        current_history_tokens = estimate_messages_tokens([
            {"role": item.get("role", ""), "content": item.get("content", "")}
            for item in current_history
        ])
        input_overhead = max(0, next_input_tokens - current_history_tokens)
        stats["next_history_tokens"] = current_history_tokens
        stats["next_context_tokens"] = input_overhead
        estimated = estimate_untracked_history_usage(
            history,
            input_overhead=input_overhead,
            history_limit=current_history_limit,
        )
        stats["input_tokens"] += estimated["input_tokens"]
        stats["output_tokens"] += estimated["output_tokens"]
        stats["total_tokens"] += estimated["total_tokens"]
        stats["request_count"] += estimated["request_count"]
        stats["estimated_request_count"] = estimated["request_count"]
        stats["estimated"] = stats["estimated"] or estimated["estimated"]
        stats["untracked_count"] = max(
            0,
            stats.get("untracked_count", 0) - estimated["request_count"],
        )
        stats["message_count"] = len(history)
        stats["next_history_message_count"] = len(current_history)
        stats["history_message_limit"] = current_history_limit
        return stats

    @staticmethod
    def _append_dynamic_context_to_last_user(messages: list[dict], context: str):
        context = str(context or "").strip()
        if not context:
            return
        suffix = "\n\n【动态上下文】\n" + context
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                messages[i]["content"] = str(messages[i].get("content", "")) + suffix
                break

    def _use_responses_api(self, api_url: str = "") -> bool:
        return use_responses_api(self._cfg, api_url)

    @Slot(str, str)
    def _on_chunk_received(self, text: str, reasoning: str):
        worker = self.sender()
        turn = self._turns.get(worker)
        if turn is None:
            return
        turn.reasoning += reasoning
        actions, turn.action_tail = consume_stream_action_tags(turn.action_tail, text)
        turn.actions.extend(action for action in actions if action not in turn.actions)
        clean = strip_action_tags(text)
        turn.text += clean
        if worker is self._worker:
            self._stream_tts_text(text, turn)
            if clean and not self._stream_output_timer.isActive():
                self._stream_output_timer.start()

    def _flush_stream_output(self):
        turn = self._turns.get(self._worker)
        if turn is not None and turn.text:
            self._set_output_text(turn.text, reply_target=turn.target)
            self._scroll_output_to_bottom()

    def _terminal_target_exists(self, conversation) -> bool | None:
        try:
            return self._db.conversation_exists(conversation)
        except sqlite3.DatabaseError:
            # A failed read is not proof of deletion. Keep the view bound, but don't publish this result.
            return None

    def _commit_reply(self, worker, turn, clean, reasoning):
        conversation = turn.target[2]
        if not clean:
            # No assistant insert to enforce its FK. An empty live conversation is still valid.
            return self._terminal_target_exists(conversation)
        usage = getattr(worker, "token_usage", None)
        try:
            self._db.add_message(conversation, "assistant", clean, strip_action_tags(reasoning or turn.reasoning),
                                 tool_trace={"llm_usage": usage} if usage else None)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorname != "SQLITE_CONSTRAINT_FOREIGNKEY":
                raise
            return False
        return True

    @Slot(str, str, list)
    def _on_response_finished(self, full_text: str, reasoning_text: str, actions: list):
        worker = self.sender()
        turn = self._turns.pop(worker, None)
        if turn is None:
            return
        target_exists = None
        try:
            acts = merged_action_tags(turn.actions, parse_action_tags(turn.action_tail + full_text))
            clean = strip_action_tags(full_text)
            target_exists = self._commit_reply(worker, turn, clean, reasoning_text)
            if not target_exists:
                return
            if turn.character_generation == self._character_generation:
                self._apply_relationship_update(turn, clean, acts)
            if worker is not self._worker:
                return
            character = turn.target[1]
            rate = emotion_tts_rate(full_text, acts)
            text_input = self._tts_input
            self._tts_input = None
            if text_input is not None:
                text_input.finish(rate, final_text=self._clean_tts_payload(clean))
            if clean:
                self._set_output_text(clean, reply_target=turn.target)
                self._history.append({"role": "assistant", "content": clean})
                limit = normalize_history_message_limit(turn.config.get("llm_compact_history_message_limit", 12), 12)
                if limit:
                    self._history = self._history[-limit:]
                if text_input is None:
                    if turn.config.get("tts_preset") == "irodori":
                        # Compact chat speaks only the final auto-continue segment.
                        turn.emotion_text = worker.take_speech_emotion(latest=True)
                    self._speak_tts_text(clean, turn, rate)
            behavior = infer_emotion_behavior(full_text, acts)
            if behavior and turn.config.get("emotion_behavior_enabled", True):
                publish_emotion_behavior(character, behavior)
            for action in acts:
                if worker is self._worker:
                    self.action_triggered.emit(action)
        finally:
            self._finish_reply_view(worker, target_exists)

    def _finish_reply_view(self, worker, target_exists: bool | None, *, model_error=False):
        if worker is not self._worker:
            return
        if target_exists is False:
            self._load_conversation(None)
            return
        if model_error or target_exists is None:
            # Only verified model errors may drain already queued playback.
            self._reset_tts(stop_player=target_exists is None)
        self._worker = None
        self._stream_output_timer.stop()
        self._set_busy(False)
        self._after_reply()

    def _set_relationship_value_text(self, field: str, text: str):
        text = text.strip()
        if not text:
            self._set_output_text(_tr("ChatWindow.set_value_hint", "请输入数值。例如：@好感度 80"))
            return
        user_key = self._user_memory_key()
        if field == "mood":
            try:
                value = int(text)
            except ValueError:
                self._set_output_text(_tr("ChatWindow.set_mood_hint", "请输入 0-100 的心情数值。例如：@当前心情 75（数值越高心情越好）"))
                return
            value = max(0, min(100, value))
            from bandori_core.relationship_memory import mood_from_intensity, MOOD_LABELS
            mood_key = mood_from_intensity(value)
            label = MOOD_LABELS[mood_key]
            self._db.upsert_relationship_state(self._character, user_key, mood=mood_key, mood_intensity=value)
            self._set_output_text(
                _tr("ChatWindow.mood_set", "已设置当前心情为：{mood}（{label}，数值 {value}/100）",
                    mood=mood_key, label=label, value=value))
            return
        try:
            value = int(text)
        except ValueError:
            self._set_output_text(_tr("ChatWindow.set_value_not_number", "请输入 0-100 的数字。"))
            return
        value = max(0, min(100, value))
        field_cn = {"affection": "好感度", "trust": "信任", "familiarity": "熟悉度"}[field]
        self._db.upsert_relationship_state(self._character, user_key, **{field: value})
        self._set_output_text(
            _tr("ChatWindow.relationship_set", "{field} 已设置为：{value}/100", field=field_cn, value=value))

    def _handle_local_memory_command(self, text: str) -> bool:
        stripped = text.strip()
        lowered = stripped.lower()
        command_result = _handle_chat_command(
            self._cfg,
            stripped,
            name_resolver=self._model_manager.get_display_name,
            token_usage_resolver=self._current_token_usage_stats,
        ) if self._cfg else None
        if command_result is not None:
            self._clear_composer()
            self._set_output_text(command_result["message"])
            return True
        if lowered in {"@memory", "/memory", "@记忆", "/记忆"}:
            self._clear_composer()
            self._set_output_text(format_character_status(
                self._db,
                self._character,
                self._user_memory_key(),
                self._model_manager.get_display_name(self._character),
                sections=("global", "memories"),
            ))
            return True
        if lowered in {"@status", "/status", "@状态", "/状态"}:
            self._clear_composer()
            self._set_output_text(format_character_status(
                self._db,
                self._character,
                self._user_memory_key(),
                self._model_manager.get_display_name(self._character),
                sections=("state",),
            ))
            return True
        for prefix in ("@remember ", "/remember ", "@记住 ", "/记住 "):
            if stripped.startswith(prefix):
                self._clear_composer()
                content = stripped[len(prefix):].strip()
                if not content:
                    self._set_output_text(_tr("ChatWindow.memory_remember_hint", "要记住什么？可以输入 @记住 你的内容。"))
                    return True
                self._db.add_character_memory(
                    self._character,
                    self._user_memory_key(),
                    "manual",
                    "用户希望我记住：" + content,
                    95,
                )
                self._db.apply_relationship_delta(
                    self._character,
                    self._user_memory_key(),
                    trust_delta=1,
                    familiarity_delta=1,
                    mood="soft",
                    mood_intensity=42,
                    event_type="manual_memory",
                    reason="用户手动添加长期记忆",
                )
                self._set_output_text(_tr("ChatWindow.memory_remembered", "已记住：{content}", content=content))
                return True
        for prefix in ("@forget ", "/forget ", "@忘记 ", "/忘记 "):
            if stripped.startswith(prefix):
                self._clear_composer()
                query = stripped[len(prefix):].strip()
                if not query:
                    self._set_output_text(_tr("ChatWindow.memory_forget_hint", "要忘记哪条记忆？可以输入 @忘记 关键词。"))
                    return True
                count = self._db.delete_character_memories_like(
                    self._character,
                    self._user_memory_key(),
                    query,
                )
                self._set_output_text(_tr("ChatWindow.memory_forget_result", "已删除 {count} 条包含\u201c{query}\u201d的长期记忆。", count=count, query=query))
                return True
        for prefix in ("@好感度 ", "/好感度 ", "@affection ", "/affection "):
            if stripped.startswith(prefix):
                self._clear_composer()
                self._set_relationship_value_text("affection", stripped[len(prefix):])
                return True
        for prefix in ("@信任 ", "/信任 ", "@trust ", "/trust "):
            if stripped.startswith(prefix):
                self._clear_composer()
                self._set_relationship_value_text("trust", stripped[len(prefix):])
                return True
        for prefix in ("@熟悉度 ", "/熟悉度 ", "@familiarity ", "/familiarity "):
            if stripped.startswith(prefix):
                self._clear_composer()
                self._set_relationship_value_text("familiarity", stripped[len(prefix):])
                return True
        for prefix in ("@当前心情 ", "/当前心情 ", "@setmood ", "/setmood "):
            if stripped.startswith(prefix):
                self._clear_composer()
                self._set_relationship_value_text("mood", stripped[len(prefix):])
                return True
        return False

    def _apply_relationship_update(self, turn, assistant_text: str, actions: list[str]):
        user_key, character, _ = turn.target
        fallback_analysis = analyze_interaction(turn.user_text, actions=actions)
        if self._start_memory_extraction(turn, assistant_text, fallback_analysis):
            return
        self._apply_relationship_analysis(
            character,
            user_key,
            fallback_analysis,
            "compact_chat",
        )

    def _apply_relationship_analysis(
        self,
        character: str,
        user_key: str,
        analysis: dict,
        event_type: str,
    ):
        self._db.apply_relationship_delta(
            character,
            user_key,
            affection_delta=analysis["affection_delta"],
            trust_delta=analysis["trust_delta"],
            familiarity_delta=analysis["familiarity_delta"],
            mood=analysis["mood"],
            mood_intensity=analysis["mood_intensity"],
            event_type=event_type,
            reason=analysis["reason"],
        )

    def _start_memory_extraction(self, turn, assistant_text, fallback_analysis) -> bool:
        user_key, character, _ = turn.target
        api_url, api_key, model_id = memory_extraction_api_config(
            turn.config,
            lambda url: use_responses_api(turn.config, url),
            chat_completions_api_url,
        )
        if not api_url or not api_key or not model_id:
            return False
        existing = self._db.get_character_memories(character, user_key, limit=12)
        global_existing = self._db.get_character_memories(GLOBAL_MEMORY_CHARACTER, user_key, limit=12)
        messages = build_memory_extraction_messages(
            turn.user_text,
            assistant_text,
            existing,
            global_memories=global_existing,
            character_name=self._model_manager.get_display_name(character),
        )
        worker = NonStreamWorker(api_url, api_key, model_id, messages, None)
        self._memory_workers[worker] = (turn.character_generation, turn.target, turn.message_id, fallback_analysis)
        worker.finished.connect(self._on_memory_extraction_finished, Qt.ConnectionType.QueuedConnection)
        worker.error.connect(self._on_memory_extraction_error, Qt.ConnectionType.QueuedConnection)
        # The subclass shadows finished() with finished(str,str,list) emitted *inside* run().
        QObject.connect(worker, SIGNAL("finished()"), self, SLOT("_on_memory_thread_finished()"),
                        Qt.ConnectionType.QueuedConnection)
        worker.start()
        return True

    @Slot()
    def _on_memory_thread_finished(self):
        self._memory_workers.pop(self.sender(), None)

    def _take_memory_receipt(self):
        worker = self.sender()
        receipt = self._memory_workers.get(worker)
        if receipt is None:
            return None
        self._memory_workers[worker] = None
        generation, (user_key, character, conversation), message_id, fallback = receipt
        if generation != self._character_generation or not self._terminal_target_exists(conversation):
            return None
        return character, user_key, message_id, fallback

    @Slot(str, str, list)
    def _on_memory_extraction_finished(self, content, _reasoning, _actions):
        source = self._take_memory_receipt()
        if source is None:
            return
        character, user_key, source_message_id, fallback_analysis = source
        relationship_analysis = parse_relationship_analysis_response(content) or fallback_analysis
        self._apply_relationship_analysis(
            character,
            user_key,
            relationship_analysis,
            "compact_chat_model",
        )
        store_extracted_memories(
            self._db,
            character,
            user_key,
            content,
            source_message_id=source_message_id,
        )

    @Slot(str)
    def _on_memory_extraction_error(self, _error):
        source = self._take_memory_receipt()
        if source is None:
            return
        character, user_key, _, fallback_analysis = source
        self._apply_relationship_analysis(
            character,
            user_key,
            fallback_analysis,
            "compact_chat",
        )

    def _clean_tts_payload(self, text: str) -> str:
        return clean_tts_payload(text, strip_search_sources=True)

    def _reset_tts(self, stop_player: bool = True):
        self._tts_generation += 1
        if stop_player:
            self._tts_target = None
        self._tts_input = None
        worker = self._tts_worker
        self._tts_worker = None
        if worker is not None and worker.isRunning():
            worker.cancel()
            self._park_cancelled_worker(worker)
        if stop_player:
            self._tts_player.stop()
            if self._tts_playing_character:
                publish_lip_sync(self._tts_playing_character, 0.0)
        self._tts_playing_character = ""

    def _stream_tts_text(self, text: str, turn):
        if turn.speech_filter is None:
            if not is_tts_enabled(_TTS_AVAILABLE, turn.config) or not should_stream_tts_input(turn.config):
                return
            turn.speech_filter = TTSStreamText()
        delta = turn.speech_filter.append(text)
        if self._tts_input is not None:
            self._tts_input.append(delta)
        elif delta.strip():
            self._tts_input = TTSInput()
            self._tts_input.append(delta)
            self._start_tts_worker(self._tts_input, turn, 1.0)

    def _speak_tts_text(self, text: str, turn, rate: float):
        if not is_tts_enabled(_TTS_AVAILABLE, turn.config):
            return
        payload = self._clean_tts_payload(text)
        if not payload:
            return
        self._reset_tts(stop_player=True)
        self._start_tts_worker(payload, turn, rate)

    def _start_tts_worker(self, text: str | TTSInput, turn, speed_rate: float):
        self._tts_target = turn.target
        character = turn.target[1]
        generation = self._tts_generation
        self._tts_playing_character = character
        config = tts_config_snapshot(turn.config)
        config["tts_speed_rate"] = speed_rate
        if turn.emotion_text:
            config["emotion_text"] = turn.emotion_text
        worker = TTSRequestWorker(0, generation, text, character, config, self)
        self._tts_worker = worker
        worker.audio_ready.connect(self._on_tts_audio_ready, Qt.ConnectionType.QueuedConnection)
        worker.error.connect(self._on_tts_error, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_tts_worker_finished, Qt.ConnectionType.QueuedConnection)
        worker.start()

    @Slot(str)
    def _on_response_error(self, error_msg: str):
        worker = self.sender()
        turn = self._turns.pop(worker, None)
        if turn is None or worker is not self._worker:
            return
        target_exists = None
        try:
            target_exists = self._terminal_target_exists(turn.target[2])
            if target_exists:
                self._set_output_text(format_llm_error_message(error_msg), reply_target=turn.target)
        finally:
            self._finish_reply_view(worker, target_exists, model_error=True)

    def _after_reply(self):
        if self.presentation_mode == "ephemeral_reply":
            self.note_activity()
        else:
            self._input.setFocus()

    def _set_busy(self, busy: bool):
        self._send_button.setEnabled(True)
        self._input.setEnabled(True)
        self._input.setPlaceholderText(
            _tr("CompactAIWindow.input_busy_stop", default="正在回复，输入 @stop 或 @停止 中断")
            if busy else _tr("CompactAIWindow.input_placeholder")
        )

    def _interrupt_generation(self):
        worker = self._worker
        turn = self._turns.pop(worker, None)
        if worker is not None:
            worker.cancel()
            self._park_cancelled_worker(worker)
        self._worker = None
        self._stream_output_timer.stop()
        self._reset_tts()
        if turn is None or not turn.text.strip():
            self._set_output_text(_tr("CompactAIWindow.response_interrupted", default="已中断当前回复。"))
        self._set_busy(False)
        self._clear_composer()
        self._input.setFocus()

    def _scroll_output_to_bottom(self):
        bar = self._output.verticalScrollBar()
        bar.setValue(bar.maximum())

    def event(self, event):
        if event.type() == QEvent.Type.DeferredDelete and (
            self._turns or self._memory_workers or self._tts_worker is not None or self._cancelled_workers
            or self._close_waiting_for_workers or any(w.isRunning() for w in self.findChildren(QThread))
        ):
            if not self.close():
                self._delete_after_close = True
                return True
        return super().event(event)

    def closeEvent(self, event):
        if self._close_waiting_for_workers:
            event.ignore()
            return
        self._clear_timer.stop()
        self._auto_hide_timer.stop()
        self._hover_reveal_timer.stop()
        self._stop_fade()
        self._stream_output_timer.stop()
        for worker in (*self._turns, *self._memory_workers):
            if worker.isRunning():
                worker.cancel()
                self._cancelled_workers.append(worker)
        self._turns.clear()
        self._memory_workers.clear()
        self._worker = None
        self._reset_tts()
        workers_to_wait = []
        for worker in list(self._cancelled_workers):
            if worker is not None and worker.isRunning():
                workers_to_wait.append(worker)
        workers_to_wait.extend(w for w in self.findChildren(QThread) if w.isRunning() and w not in workers_to_wait)
        for worker in workers_to_wait:
            worker.wait(250)
        if any(worker is not None and worker.isRunning() for worker in workers_to_wait):
            event.ignore()
            self._close_waiting_for_workers = True
            self.setEnabled(False)
            def retry_close():
                self._close_waiting_for_workers = False
                if self.close() and self._delete_after_close:
                    self.deleteLater()
            QTimer.singleShot(1000, self, retry_close)
            return
        self._cancelled_workers.clear()
        self._db.close()
        if self._surface_controller is not None:
            self._surface_controller.unregister_surface(self)
            self._surface_controller = None
        super().closeEvent(event)
