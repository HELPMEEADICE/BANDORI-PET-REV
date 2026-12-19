"""Capture original Qt widgets or Slint fixtures in fresh, offline processes."""

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
NAMES = {"kasumi": "户山香澄", "arisa": "市谷有咲", "tae": "花园多惠"}
TEXT = "下周六下午三点，一起去练习室吧！"
REPLY = "好呀！我会带上吉他。\n这次从第一小节开始，一起练习新歌吧！"


class Models:
    characters = list(NAMES)
    bands = [{"display": "Poppin'Party", "characters": characters}]

    def get_display_name(self, character):
        return NAMES[character]

    def get_character_band(self, character):
        return "poppin"

    def get_band_display_name(self, band):
        return "Poppin'Party"

    def get_character_image_path(self, character):
        return ""

    def get_character_image_data(self, character):
        return b""


class Config(dict):
    def set(self, key, value):
        self[key] = value

    def save(self):
        return True

    def load(self):
        pass


class History:
    """Read-only fixture. No production database is opened even for reads."""

    def get_conversations(self, character="", user_key=None):
        return [
            {
                "id": i,
                "character": name,
                "last_message_content": REPLY,
                "created_at": f"2025-04-0{4 - i} 14:05:00",
            }
            for i, name in enumerate(NAMES, 1)
            if not character or name == character
        ]

    def get_last_conversation(self, character, user_key):
        return self.get_conversations(character)[0]

    def get_group_chats(self, user_key):
        return [
            {
                "group_key": "__group__:arisa|kasumi",
                "conversation_id": "group-1",
                "content": TEXT,
                "created_at": "2025-04-03 14:04:00",
            }
        ]

    def get_group_display_name(self, key):
        return ""

    def get_group_conversations(self, key, user_key):
        return self.get_group_chats(user_key)

    def get_group_conversation_temporary_background(self, *args):
        return ""

    def get_group_messages(self, key, conversation, **kwargs):
        messages = self.get_messages(1, limit=2)
        messages[1]["content"] = "【户山香澄】\n" + REPLY
        messages.append(
            {
                "role": "assistant",
                "id": 3,
                "content": "【市谷有咲】\n记得带上谱子。",
                "created_at": "2025-04-03 14:06:00",
            }
        )
        return messages

    def get_messages(self, conv, limit):
        return [
            {"role": "user", "id": 1, "content": TEXT, "created_at": "2025-04-03 14:04:00"},
            {"role": "assistant", "id": 2, "content": REPLY, "created_at": "2025-04-03 14:05:00"},
        ]

    def get_first_user_message_content(self, conv):
        return TEXT

    def get_conversation_temporary_background(self, conv):
        return ""

    def delete_empty_conversations(self, *args):
        pass

    def close(self):
        pass


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("Network access is disabled during chat captures")
    if event == "open" and isinstance(args[0], (str, os.PathLike)):
        path = Path(args[0])
        if path.name.startswith(("config.json", "data.db")) and not path.resolve().is_relative_to(Path.cwd()):
            raise RuntimeError("Unexpected access to configuration or history outside the fixture")


def render(output, theme, scale, qt_path):
    sys.addaudithook(offline)
    if qt_path:
        sys.path.insert(0, str(qt_path))
    sys.path.insert(0, str(ROOT))
    from bandori_core import process_utils

    # Also redirect app_base_dir so legacy data migration cannot see a real DB.
    work = Path.cwd()
    process_utils.app_base_dir = process_utils.app_data_dir = lambda: work
    shutil.copytree(ROOT / "lang", work / "lang")
    from PySide6.QtCore import Qt, QPoint, QRect
    from PySide6.QtGui import QImage, QFontDatabase
    from PySide6.QtWidgets import QApplication, QWidget, QMenu
    from PySide6.QtTest import QTest
    import PySide6
    from bandori_core.app_theme import apply_app_theme
    from bandori_core.i18n_manager import set_language
    from bandori_core import database_manager

    database_manager.DatabaseManager = History
    from chat_window import ChatWindow
    from chat_window.widgets import (
        GroupRenameDialog,
        TemporaryBackgroundDialog,
        ImagePreviewDialog,
        SearchSourcePopup,
    )
    from bandori_chat.compact_ai_window import CompactAIWindow
    import qfluentwidgets

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication([])
    app.setCursorFlashTime(0)
    if not QFontDatabase.families(QFontDatabase.WritingSystem.SimplifiedChinese):
        raise RuntimeError("A Simplified Chinese font is required for these fixtures")
    set_language("zh_CN")
    apply_app_theme(theme == "dark")
    output.mkdir(exist_ok=True, parents=True)
    if qt_path and not Path(PySide6.__file__).resolve().is_relative_to(qt_path):
        raise RuntimeError("Unexpected PySide6 installation")
    if app.primaryScreen().logicalDotsPerInch() != 96:
        raise RuntimeError("The fixtures require 96 logical DPI")

    def capture(widget, name):
        widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        widget.show()
        QTest.qWait(300)
        pixmap = widget.grab()
        dpr = pixmap.devicePixelRatio()
        if abs(dpr - scale / 100) > 0.001:
            raise RuntimeError(f"Expected {scale}%, Qt used {dpr}.")
        controls = {}
        for child in [widget, *widget.findChildren(QWidget)]:
            if not child.isVisibleTo(widget) or not child.size().isValid():
                continue
            origin = child.mapTo(widget, QPoint(0, 0))
            label = child.objectName() or type(child).__name__
            controls.setdefault(label, []).append(
                [
                    int(dpr * n + (0.5 if n >= 0 else -0.5))
                    for n in (origin.x(), origin.y(), origin.x() + child.width(), origin.y() + child.height())
                ]
            )
        metadata = dict(
            scene=name,
            scale=scale,
            theme=theme,
            lang="zh_CN",
            os=platform.system(),
            arch=platform.machine(),
            dpi=app.primaryScreen().logicalDotsPerInch(),
            fluent=getattr(qfluentwidgets, "__version__", None),
            backend=app.platformName(),
            qt=PySide6.__version__,
            font=app.font().families(),
            size=[pixmap.width(), pixmap.height()],
            controls=controls,
        )
        if not pixmap.save(str(output / (name + ".png"))):
            raise RuntimeError(f"Could not write {name}")
        (output / (name + ".json")).write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def popup(widget, name):
        capture(widget, name)
        widget.hide()
        widget.deleteLater()

    def menu_scene(invoke, name):
        class Menu(QMenu):
            def exec(self, *args):
                self.adjustSize()
                popup(self, name)

        with patch("chat_window.chat_window.QMenu", Menu):
            invoke()

    def chat_window(**kwargs):
        return ChatWindow("kasumi", Models(), None, Config(**kwargs))

    chat = chat_window(group_chat_sidebar_collapsed=False)
    capture(chat, "messages")
    menu_scene(chat._show_new_chat_picker, "picker")
    menu_scene(chat._show_conversation_history, "history")
    menu_scene(lambda: chat._show_group_chat_context_menu(["kasumi", "arisa"], QPoint()), "sidebar-menu")
    popup(GroupRenameDialog("练习室", chat), "rename")
    popup(TemporaryBackgroundDialog("周六下午，大家在练习室集合。", chat), "background")
    popup(SearchSourcePopup("练习笔记", "https://example.invalid/notes", chat), "source")
    sample_path = work / "附件.png"
    sample = QImage(320, 180, QImage.Format.Format_RGB32)
    sample.fill(0xFF3479A8)
    if not sample.save(str(sample_path)):
        raise RuntimeError("Cannot create attachment fixture")
    popup(ImagePreviewDialog(str(sample_path), sample_path.name, chat), "preview")
    chat._set_composer_drag_active(True)
    capture(chat, "drop")
    chat._set_composer_drag_active(False)
    chat._pending_attachments = [dict(type="image", name=sample_path.name, path=str(sample_path))]
    chat._refresh_attachment_previews()
    chat._input.setPlainText("第一行\n第二行\n第三行\n第四行\n第五行")
    capture(chat, "attachment")
    chat.hide()
    chat = chat_window(group_chat_sidebar_collapsed=True)
    capture(chat, "collapsed")
    bubble = chat._message_bubbles()[-1]
    bubble.set_reasoning("时间和地点已经确定。")
    bubble.set_search_sources([{"title": "练习笔记", "url": "https://example.invalid/notes"}])
    capture(chat, "reasoning")
    bubble._toggle_reasoning_collapsed()
    capture(chat, "reasoning-toggle")
    bubble.start_edit()
    capture(chat, "edit")
    chat.hide()
    chat = ChatWindow(
        "kasumi", Models(), None, Config(chat_window_normal_window=True), group_characters=["kasumi", "arisa"]
    )
    capture(chat, "group")
    chat.hide()
    mini = CompactAIWindow("kasumi", Models(), Config(compact_ai_window_enabled=True))
    mini._set_output_text(TEXT, animated=False)
    capture(mini, "compact")
    mini.presentation_mode = "passive_bubble"
    mini._input_shell.hide()
    mini.setMinimumHeight(0)
    mini._pet_geo = QRect(0, 300, mini.width(), 200)
    mini.move(0, 0)
    mini.refresh_theme()
    mini._set_output_text(TEXT, animated=False)
    capture(mini, "passive")
    mini.presentation_mode = "ephemeral_reply"
    mini._input_shell.show()
    mini.setMinimumHeight(96)
    mini.refresh_theme()
    mini._set_output_text(TEXT, animated=False)
    capture(mini, "ephemeral")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument(
        "--qt-path", type=Path, help="Optional pip --target directory for the reference PySide6"
    )
    runtime.add_argument("--slint", type=Path, help="Built chat-ui capture example executable")
    parser.add_argument("--scales", nargs="+", type=int, default=[100, 125, 150])
    parser.add_argument("--themes", nargs="+", choices=["light", "dark"], default=["light", "dark"])
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.output is None:
        args.output = ROOT / "test-results/chat-visual" / ("slint" if args.slint else "qt")
    if args.worker:
        if Path.cwd() == ROOT or not Path.cwd().name.startswith("chat-visual-"):
            parser.error("Worker requires a temporary workspace")
        render(args.output, args.themes[0], args.scales[0], args.qt_path)
        return
    for scale in args.scales:
        for theme in args.themes:
            out = args.output.resolve() / f"{scale}-{theme}"
            with tempfile.TemporaryDirectory(prefix="chat-visual-") as temp:
                if args.slint:
                    env = dict(
                        os.environ,
                        SLINT_BACKEND="winit-software",
                        SLINT_SCALE_FACTOR=str(scale / 100),
                        BANDORI_PET_DATA_DIR=temp,
                    )
                    subprocess.run(
                        [str(args.slint.resolve()), str(out), theme], cwd=temp, env=env, check=True
                    )
                    print(out)
                    continue
                env = dict(
                    os.environ,
                    QT_QPA_PLATFORM="windows" if sys.platform == "win32" else "offscreen",
                    QT_ENABLE_HIGHDPI_SCALING="1",
                    QT_FONT_DPI="96",
                    QT_SCALE_FACTOR=str(scale / 100),
                    QT_SCALE_FACTOR_ROUNDING_POLICY="PassThrough",
                    BANDORI_PET_DATA_DIR=temp,
                )
                qt = ["--qt-path", str(args.qt_path.resolve())] if args.qt_path else []
                subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-I",
                        str(Path(__file__).resolve()),
                        "--worker",
                        "--themes",
                        theme,
                        "--scales",
                        str(scale),
                        "--output",
                        str(out),
                        *qt,
                    ],
                    cwd=temp,
                    env=env,
                    check=True,
                )
                print(out)


if __name__ == "__main__":
    main()
