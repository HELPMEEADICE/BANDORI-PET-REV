import os
import threading
import time
from types import MethodType, SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QObject, QSize
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QSystemTrayIcon

from bandori_models import model_manager
from bandori_core.config_manager import ConfigManager
from bandori_models.model_manager import ModelManager
from bandori_models.zst_model_archive import load_virtual_bytes
from chat_window.avatar_utils import _rounded_avatar_pixmap
from chat_window.chat_window import ChatWindow
from chat_window.message_bubble import MessageBubble
from chat_window.widgets import GroupChatListRow
from settings_window.settings_window import SettingsWindow
from settings_window.workers import ModelDetailImageWorker
from tests.test_native_assets import write_archive


@pytest.fixture
def portrait_archive(tmp_path):
    image = QImage(48, 96, QImage.Format.Format_ARGB32)
    image.fill(0xFF5588AA)
    portrait = tmp_path / "portrait.png"
    assert image.save(str(portrait))
    archive = tmp_path / "tomorin.zst"
    write_archive(archive, {
        "character.png": portrait.read_bytes(),
        "casual/model.json": b"{}",
    })
    return archive, portrait.read_bytes()


@pytest.mark.parametrize("full_scan", [False, True])
def test_portrait_recovers_after_startup_archive_scan_fails(portrait_archive, full_scan):
    archive, expected = portrait_archive
    with patch.object(model_manager, "model_search_dirs", return_value=[archive.parent]):
        contents = archive.read_bytes()
        archive.write_bytes(b"incomplete archive")
        manager = ModelManager(scan_models=full_scan)
        archive.write_bytes(contents)
        assert not manager._character_images.get("tomorin")
        assert manager.get_character_image_path("tomorin") == ""
        assert manager.get_character_image_data("tomorin") == expected


@pytest.mark.parametrize("first_result", [OSError("busy"), b""])
def test_transient_archive_read_failure_recovers_in_same_request(portrait_archive, first_result):
    archive, expected = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::character.png"
    with patch.object(model_manager, "load_virtual_bytes", side_effect=[first_result, expected]) as read:
        data = manager.get_character_image_data("tomorin")
    assert data == expected
    assert read.call_count == 2


def test_stale_portrait_member_is_rediscovered_after_archive_replacement(portrait_archive):
    archive, expected = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::old-character.png"
    with patch.object(model_manager, "model_search_dirs", return_value=[archive.parent]):
        assert manager.get_character_image_data("tomorin") == expected
    assert manager._character_images["tomorin"].endswith("::character.png")


def test_missing_local_portrait_is_rediscovered(tmp_path):
    character_dir = tmp_path / "tomorin"
    character_dir.mkdir()
    portrait = character_dir / "character.webp"
    portrait.write_bytes(b"portrait")
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = str(character_dir / "character.png")
    with patch.object(model_manager, "model_search_dirs", return_value=[tmp_path]):
        assert manager.get_character_image_path("tomorin") == str(portrait.resolve())


def test_detail_worker_and_chat_avatar_recover_from_transient_read_failure(portrait_archive):
    app = QApplication.instance() or QApplication([])
    archive, expected = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::character.png"
    worker = ModelDetailImageWorker(manager, "tomorin", image_size=QSize(48, 96))
    results = []
    worker.image_loaded.connect(results.append)
    with patch.object(model_manager, "load_virtual_bytes", side_effect=[OSError("busy"), expected]):
        worker.start()
        assert worker.wait(5000)
    app.processEvents()
    assert len(results) == 1
    assert not results[0]["image"].isNull()

    attempts = 0

    def fail_once(path, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("busy")
        return load_virtual_bytes(path, **kwargs)

    with patch.object(model_manager, "load_virtual_bytes", side_effect=fail_once):
        data = manager.get_character_image_data("tomorin")
        assert not _rounded_avatar_pixmap(data=data, focus="head").isNull()


def test_settings_does_not_cache_failed_decode(portrait_archive):
    app = QApplication.instance() or QApplication([])
    archive, expected = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::character.png"
    window = SettingsWindow.__new__(SettingsWindow)
    window._model_manager = manager
    window._detail_image_pixmap_cache = {}
    with patch.object(model_manager, "load_virtual_bytes", side_effect=[OSError("busy")] * 2 + [expected]):
        assert window._load_detail_character_pixmap("tomorin") is None
        assert "tomorin" not in window._detail_image_pixmap_cache
        assert not window._load_detail_character_pixmap("tomorin").isNull()
    app.processEvents()


def test_permanent_archive_failure_stops_after_one_retry(portrait_archive):
    archive, _ = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::character.png"
    with patch.object(model_manager, "load_virtual_bytes", side_effect=OSError("unavailable")) as read:
        assert manager.get_character_image_data("tomorin") == b""
    assert read.call_count == 2


def test_successful_detail_decode_is_cached_without_rereading_archive(portrait_archive):
    app = QApplication.instance() or QApplication([])
    archive, expected = portrait_archive
    manager = ModelManager(discover_models=False)
    manager._character_images["tomorin"] = f"{archive}::character.png"
    window = SettingsWindow.__new__(SettingsWindow)
    window._model_manager = manager
    window._detail_image_pixmap_cache = {}
    with patch.object(model_manager, "load_virtual_bytes", return_value=expected) as read:
        first = window._load_detail_character_pixmap("tomorin")
        assert not first.isNull()
        assert window._load_detail_character_pixmap("tomorin") is first
    read.assert_called_once()
    app.processEvents()


@pytest.mark.parametrize("first_read,recovers", [(b"broken", True), (OSError("busy"), True), (b"", False)])
def test_late_portrait_failure_retries_without_switching_pages(portrait_archive, first_read, recovers):
    app = QApplication.instance() or QApplication([])
    archive, expected = portrait_archive
    with patch.object(model_manager, "model_search_dirs", return_value=[archive.parent]):
        manager = ModelManager()
    window = SettingsWindow(manager, "tomorin", "casual", show_launch=False)
    try:
        results = [first_read, expected if recovers else b""]
        with patch.object(manager, "get_character_image_data", side_effect=results) as read:
            window.show()
            # Keep giving the Python image worker a chance to run even after
            # the entrance animation stops waking the Qt event loop.
            deadline = time.monotonic() + 0.9
            while time.monotonic() < deadline:
                QTest.qWait(10)
            assert window._detail_image.isVisible()
            if recovers:
                assert not window._detail_image.pixmap().isNull()
            else:
                assert window._detail_image.text() == manager.get_display_name("tomorin")
                assert "tomorin" not in window._detail_image_pixmap_cache
            assert read.call_count == 2
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("load_during_entrance", [False, True])
@pytest.mark.parametrize("selected_index", [0, 1])
def test_first_tray_open_paints_portrait_without_changing_pages(portrait_archive, load_during_entrance, selected_index):
    app = QApplication.instance() or QApplication([])
    archive, _ = portrait_archive
    second_archive = archive.with_name("soyorin.zst")
    # Match the indexed PNGs with transparent backgrounds in the model packs.
    second_image = QImage(48, 96, QImage.Format.Format_Indexed8)
    second_image.setColorTable([0, 0xFFAA8855])
    second_image.fill(1)
    second_image.setPixel(0, 0, 0)
    second_portrait = archive.with_name("second.png")
    assert second_image.save(str(second_portrait))
    write_archive(second_archive, {
        "character.png": second_portrait.read_bytes(),
        "casual/model.json": b"{}",
    })
    with patch.object(model_manager, "model_search_dirs", return_value=[archive.parent]):
        manager = ModelManager()
    characters = ["tomorin", "soyorin"]
    selected_character = characters[selected_index]
    cfg = ConfigManager(archive.parent / "config.json")
    cfg.set("models", [{"character": character, "costume": "casual"} for character in characters])
    release_image = threading.Event()
    read_image = manager.get_character_image_data

    def delayed_image(character):
        assert release_image.wait(5)
        return read_image(character)

    def wait_until(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert predicate()

    with patch.object(manager, "get_character_image_data", side_effect=delayed_image) as image_reads:
        window = SettingsWindow(manager, current_char=selected_character, current_costume="casual",
                                show_launch=False, keep_alive_on_close=True, config_manager=cfg)
        shows = []

        class PortraitObserver(QObject):
            def eventFilter(self, label, event):
                if event.type() == QEvent.Type.Show:
                    shows.append((window.windowOpacity(), not label.pixmap().isNull()))
                return False

        observer = PortraitObserver(window)
        window._detail_image.installEventFilter(observer)
        tray = QSystemTrayIcon()
        tray.activated.connect(lambda reason: window.showNormal()
                               if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        try:
            # The hidden constructor must not race the first native Show with
            # an image decoded/applied before the window is ready to paint.
            QTest.qWait(20)
            image_reads.assert_not_called()
            if not load_during_entrance:
                release_image.set()
                wait_until(lambda: window._model_detail_image_worker is None)
            tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
            if load_during_entrance:
                QTest.qWait(150)
                release_image.set()
            QTest.qWait(400)
            wait_until(lambda: window._model_detail_image_worker is None
                       and window._model_detail_metadata_worker is None
                       and window.windowOpacity() == 1.0)

            def assert_portrait_painted():
                assert window._selected_list_character == selected_character
                label = window._detail_image
                wait_until(label.isVisible)
                assert not label.pixmap().isNull()
                assert label.text() == ""
                center = label.mapTo(window, label.rect().center())
                expected_color = ["#5588aa", "#aa8855"][selected_index]
                # QWidget.grab() repaints the tree, masking a stale first frame.
                # The offscreen platform can read the existing backing store.
                if app.platformName() == "offscreen":
                    def displayed():
                        frame = window.screen().grabWindow(window.winId())
                        point = center * frame.devicePixelRatio()
                        return frame.toImage().pixelColor(point).name() == expected_color

                    wait_until(displayed)
                else:
                    frame = window.grab()
                    point = center * frame.devicePixelRatio()
                    assert frame.toImage().pixelColor(point).name() == expected_color
                assert shows == [(1.0, True)]
                shows.clear()

            assert_portrait_painted()
            window._on_nav_selected("behavior")
            window._on_nav_selected("characters")
            assert_portrait_painted()
            assert image_reads.call_count == 1
            # Closing to the tray releases image resources; the next tray open
            # must restore the portrait as well.
            window.close()
            assert window._detail_image.pixmap().isNull()
            tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
            wait_until(lambda: window._model_detail_image_worker is None
                       and window._model_detail_metadata_worker is None)
            assert_portrait_painted()
        finally:
            release_image.set()
            window._keep_alive_on_close = False
            window.close()
            window.deleteLater()
            tray.deleteLater()
            app.processEvents()


@pytest.mark.parametrize("view", ["sidebar", "title", "message"])
@pytest.mark.parametrize("failure", ["startup_scan", "first_read"])
def test_chat_avatar_widgets_recover_on_first_open(portrait_archive, view, failure):
    app = QApplication.instance() or QApplication([])
    archive, expected = portrait_archive
    with patch.object(model_manager, "model_search_dirs", return_value=[archive.parent]):
        contents = archive.read_bytes()
        archive.write_bytes(b"incomplete archive")
        manager = ModelManager(scan_models=False)
        archive.write_bytes(contents)
        if failure == "first_read":
            manager._character_images["tomorin"] = f"{archive}::character.png"
        harness = SimpleNamespace(
            _model_manager=manager, _chat_avatar_paths={},
            _normalize_group_characters=lambda characters: characters,
            _title_avatar_character=lambda: "tomorin",
            _title_avatar=QLabel(), _display_name="Tomori",
        )
        harness._avatar_info_for_character = MethodType(ChatWindow._avatar_info_for_character, harness)
        responses = [OSError("busy"), expected] if failure == "first_read" else [expected]
        with patch.object(model_manager, "load_virtual_bytes", side_effect=responses):
            if view == "sidebar":
                pixmap = ChatWindow._chat_avatar_pixmap_for_characters(harness, ["tomorin"])
                widget = GroupChatListRow(["tomorin"], "Tomori", "hello", True, avatar_pixmap=pixmap)
                label = widget.findChild(QLabel, "GroupListAvatar")
            elif view == "title":
                ChatWindow._update_title_avatar(harness)
                widget = label = harness._title_avatar
            else:
                path, data, focus = harness._avatar_info_for_character("tomorin")
                widget = MessageBubble("hello", "assistant", author="Tomori",
                                       avatar_path=path, avatar_data=data, avatar_focus=focus)
                label = widget._avatar
        assert not label.pixmap().isNull()
        assert label.text() == ""
        widget.close()
        widget.deleteLater()
        if view != "title":
            harness._title_avatar.deleteLater()
        app.processEvents()
