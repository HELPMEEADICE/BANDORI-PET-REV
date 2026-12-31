"""Interaction and persistence checks for the Fluent settings forms."""

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QVBoxLayout, QWidget

from bandori_core.config_manager import ConfigManager
from bandori_core.data_package import DATA_CATEGORY_CHAT
from bandori_core.i18n_manager import current_language, set_language, tr
from bandori_models.model_manager import ModelManager
from settings_window.constants import FluentIcon, MessageBoxBase, StrongBodyLabel, SwitchButton
from settings_window.setting_cards import SettingsGroup, relative_luminance, swatch_ink
from settings_window.settings_window import SettingsWindow


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    previous = current_language()
    set_language("zh_CN")
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    panel = SettingsWindow(
        ModelManager(discover_models=False), config_manager=ConfigManager(tmp_path / "settings.json"),
        show_launch=False,
    )
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    app.processEvents()
    yield panel
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    set_language(previous)


def test_nested_group_keeps_header_switch_independent_from_disclosure(window, monkeypatch):
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    page = QWidget(window)
    page.setProperty("sectionAccent", "#7c3aed")
    listing = QWidget(page)
    QVBoxLayout(page).addWidget(listing)
    switch = SwitchButton(listing)
    title = "<b>Example</b>"
    group = SettingsGroup(QVBoxLayout(listing), title, FluentIcon.DEVELOPER_TOOLS,
                          collapsible=True, header_action=switch)
    page.resize(440, 270)
    page.show()
    QApplication.processEvents()
    assert group._accent == QColor("#7c3aed")
    caption = group.findChild(StrongBodyLabel)
    assert caption.textFormat() == Qt.TextFormat.PlainText and caption.text() == title
    for child in (switch.label, switch.indicator):
        before = switch.isChecked()
        QTest.mouseClick(child, Qt.MouseButton.LeftButton)
        assert switch.isChecked() != before
        assert not group.toggle.isChecked() and group.body.isHidden()
    QTest.keyClick(group.toggle, Qt.Key.Key_Return)
    assert group.body.isVisible() and not switch.isChecked()
    QTest.keyClick(switch.indicator, Qt.Key.Key_Space)
    assert group.body.isVisible() and switch.isChecked()


def test_quick_settings_keep_hidden_compatibility_choices_when_applying(window, monkeypatch):
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    panel = window._model_list_scroll.parentWidget()
    group = panel.findChild(SettingsGroup)
    assert not group.toggle.isChecked()
    assert window._lang_combo.geometry().right() <= panel.width() - 8
    assert window._lang_combo.currentData() == "zh_CN"
    assert not window._auto_start_switch.isEnabled()
    QTest.keyClick(group.toggle, Qt.Key.Key_Space)
    for switch in (window._game_topmost_switch, window._obs_window_capture_compatible_switch):
        assert switch.isVisible() and switch.indicator.accessibleName()
        switch.setChecked(True)
    group.setExpanded(False)
    assert not window._game_topmost_switch.isVisible()
    window._apply_btn.click()
    assert window._cfg.get("game_topmost") and window._cfg.get("obs_window_capture_compatible")


@pytest.mark.parametrize("language", ["zh_CN", "ru_RU"])
def test_about_preserves_update_state_and_project_destinations(window, monkeypatch, language):
    from settings_window.pages import about

    set_language(language)
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    opened = []
    monkeypatch.setattr(about.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    window._on_nav_selected("about")
    info = SimpleNamespace(
        latest_version="5.0.0-preview", channel="portable", asset_name="portable.zip", asset_size=2048,
        can_update=True, update_available=True, summary="Notes", detail="",
    )
    window._on_app_update_checked(info)
    details = next(g for g in window._about_page.findChildren(SettingsGroup) if g.toggle)
    for width in (410, 662):
        window._page_scroll.setFixedWidth(width)
        details.setExpanded(width == 410)
        QTest.qWait(40)  # Let the scroll area apply the stacked button rows.
        assert window._page_scroll.horizontalScrollBar().maximum() == 0
        assert window._apply_update_btn.isEnabled() and window._pending_update_info is info
        assert info.latest_version in window._update_status_label.text()
        assert info.latest_version in (window._apply_update_btn.text() + window._apply_update_btn.toolTip())
        assert info.asset_name in window._update_detail_label.text()
        assert window._about_links.isVisible() == (width == 410)
        for label in details.body.findChildren(QLabel):
            if label.isVisible() and label.wordWrap():
                assert label.height() >= label.heightForWidth(label.width()) - 1
    info.latest_version = "5.0.0-preview-with-unusually-long-release-and-build-identifiers"
    window._on_app_update_checked(info)
    assert window._apply_update_btn.text() == tr("SettingsWindow.update_apply")
    assert info.latest_version in window._apply_update_btn.toolTip()
    for button in window._about_page.findChildren(about.PushButton):
        if button.toolTip().startswith("https://"):
            button.click()
    assert opened == [about.PROJECT_REPO_URL, about.PROJECT_LICENSE_URL, about.PROJECT_QQ_GROUP_URL]


def test_setup_exposes_missing_packages_recovery_and_progress_outside_manual_guide(window, monkeypatch):
    monkeypatch.setattr(window, "_available_model_count", lambda: 0)
    monkeypatch.setattr(window, "_expected_model_package_keys", lambda: ["one", "two"])
    monkeypatch.setattr(window, "_installed_model_package_keys", lambda: [])
    nested = []
    monkeypatch.setattr(window, "_nested_models_entries", lambda: nested)
    page = window._build_wizard_model_page()
    page.setParent(window)
    page.resize(1000, 500)
    page.show()
    window._update_wizard_model_status()
    guide = next(g for g in page.findChildren(SettingsGroup) if g.toggle)
    assert guide.body.isHidden()
    assert window._wizard_download_missing_btn.isEnabled()
    assert window._wizard_fix_nested_btn.isHidden()
    assert "2" in window._wizard_model_missing_label.text()
    nested.append("one")
    window._model_download_running = True
    window._update_wizard_model_status()
    assert not window._wizard_download_missing_btn.isEnabled()
    for widget in (window._wizard_model_nested_label, window._wizard_open_nested_btn, window._wizard_fix_nested_btn):
        assert widget.isVisible()
    assert guide.body.isHidden()
    window._model_download_running = False


def test_navigation_keyboard_and_wrapping(window):
    bar = window._page_scroll.verticalScrollBar()
    for key in ("llm", "compact_window", "quality"):
        window._on_nav_selected(key)
        QApplication.processEvents()
        page = window._pages[key]
        assert bar.value() == 0
        for group in page.findChildren(SettingsGroup):
            if group.toggle:
                assert group.toggle.accessibleName() and group.body.isHidden()
                QTest.keyClick(group.toggle, Qt.Key.Key_Return)
                animation = group._panel.animation
                if animation.state() == QAbstractAnimation.State.Running:
                    animation.setCurrentTime(animation.duration())
                assert group.body.isVisible()
                QTest.keyClick(group.toggle, Qt.Key.Key_Space)
                if animation.state() == QAbstractAnimation.State.Running:
                    animation.setCurrentTime(0)
                assert group.body.isHidden()
                group.setExpanded(True)
        QApplication.processEvents()
        for label in page.findChildren(QLabel):
            if label.isVisible() and label.wordWrap():
                assert label.sizePolicy().hasHeightForWidth(), label.text()
        bar.setValue(bar.maximum())
        assert bar.value() > 0

    window._quality_combo.setCurrentIndex(0)
    QTest.keyClick(window._quality_combo, Qt.Key.Key_Down)
    assert window._quality_combo.currentData() == window._live2d_quality == "balanced"
    assert window._quality_combo.accessibleDescription() == window._quality_detail.text()
    assert not window._fps_slider.isEnabled()
    QTest.keyClick(window._vsync_switch.indicator, Qt.Key.Key_Space)
    assert window._fps_slider.isEnabled()
    window._moc3_leg_crop_switch.setChecked(True)
    assert window._moc3_visible_height_input.isEnabled()
    window._moc3_visible_height_slider.setValue(640)
    assert window._moc3_visible_height_input.text() == "640"


def test_reveal_clips_full_rows_reverses_and_settles_on_navigation(window, monkeypatch):
    window._on_nav_selected("llm")
    QApplication.processEvents()
    group = window._llm_profile_group
    toggle, panel, body = group.toggle, group._panel, group.body
    animation = panel.animation
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: True)
    window._llm_api_profile_name.setText("Draft")
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert animation.state() == QAbstractAnimation.State.Running
    assert not toggle._keyboard_focus
    animation.setCurrentTime(animation.duration() // 2)
    halfway = panel.maximumHeight()
    assert 0 < halfway < body.minimumHeight()
    assert 0 < group._arrow.angle < 90
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert animation.direction() == QAbstractAnimation.Direction.Backward
    assert panel.maximumHeight() == halfway
    animation.setCurrentTime(animation.duration() // 4)
    assert 0 < panel.maximumHeight() < halfway
    QTest.keyClick(toggle, Qt.Key.Key_Return)
    assert toggle._keyboard_focus and animation.direction() == QAbstractAnimation.Direction.Forward
    window._on_nav_selected("quality")
    assert animation.state() == QAbstractAnimation.State.Stopped
    assert group._arrow.angle == 90 and not body.isHidden()
    assert not panel.minimumHeight() and not body.minimumHeight()
    assert panel.maximumHeight() == body.maximumHeight()
    window._on_nav_selected("llm")
    assert window._llm_api_profile_name.text() == "Draft"
    group.setExpanded(False)
    animation.setCurrentTime(animation.duration() // 2)
    assert 0 < group._arrow.angle < 90
    window.hide()
    assert body.isHidden() and group._arrow.angle == 0
    assert animation.state() == QAbstractAnimation.State.Stopped


def test_reveal_respects_disabled_motion_and_uses_neutral_input_focus(window, monkeypatch):
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: False)
    for key in ("llm", "compact_window", "quality"):
        window._on_nav_selected(key)
        for group in window._pages[key].findChildren(SettingsGroup):
            if not group.toggle:
                continue
            for expanded in (True, False):
                group.setExpanded(expanded)
                assert group._panel.animation.state() == QAbstractAnimation.State.Stopped
                assert group.body.isHidden() != expanded
                assert group._arrow.angle == (90 if expanded else 0)
    for control in (window._ai_status_token_input, window._ai_status_port_input, window._live2d_scale_input):
        ink = control.focusedBorderColor()
        assert max(ink.getRgb()[:3]) - min(ink.getRgb()[:3]) < 15


@pytest.mark.parametrize(("key", "index"), [
    ("llm", 0), ("compact_window", 0), ("quality", 0), ("pov", 0), ("character_persona", 0),
    ("asr", 0), ("asr", 1),
    ("chat_integration", 0), ("chat_integration", 1), ("chat_integration", 2), ("companion", 0),
    ("download_management", 1), ("plugins", 0), ("plugins", 1),
    ("relationship_guide", 1), ("about", 0), ("reminders", 0), ("mcp_computer", 0),
])
def test_reveal_never_paints_a_partially_updated_layout(window, monkeypatch, key, index):
    if key == "asr":
        from bandori_audio import asr_manager
        monkeypatch.setattr(asr_manager, "model_ready", lambda: True)
        monkeypatch.setattr(asr_manager, "last_device", lambda: "")
        monkeypatch.setattr(asr_manager.ASRDeviceQuery, "start", lambda query: query.finished.emit())
    if key == "download_management":
        # Two collections exercise the nested list layouts without scanning disk.
        monkeypatch.setattr(window, "_refresh_download_management_page", lambda: None)
        monkeypatch.setattr(window, "_download_manager_band_data", lambda: [
            {"id": "band", "characters": ["one"]},
            {"id": "rs_school_a", "characters": ["two", "three"]},
        ])
    if key == "plugins":
        from PySide6.QtCore import QTimer

        def request_async(method, params, done, *, timeout_ms):
            if method == "component.plugins.list":
                assert params == {} and timeout_ms > 0
                result = [{"id": "my.plugin", "language": "lua"}]
            else:
                assert method == "component.contributions.list"
                assert params == {"kind": "ui", "location": "settings_page"}
                result = []
            QTimer.singleShot(0, window, lambda: done(result, None))

        window._plugin_bridge = SimpleNamespace(
            connect=lambda: True, peer=object(), available=True, request_async=request_async,
        )
    if key in {"asr", "companion", "download_management", "plugins", "relationship_guide", "about"}:
        # Keep the collapsed form taller than the viewport so each pixel
        # revealed also moves the bottom of the scroll area content.
        window._page_scroll.setFixedHeight(320 if key in {"download_management", "plugins"} else 400)
    window._on_nav_selected(key)
    page = window._pages[key]
    if key == "plugins":
        QApplication.processEvents()
        QApplication.processEvents()
        assert "my.plugin" in window._plugin_cards
        assert not window._plugin_ui_pending
    if key == "download_management":
        window._populate_download_management_page([
            dict(character=name, display=name, archives=[], folders=[], archive_size=0, folder_size=0, catalogued=True)
            for name in ("one", "two", "three")
        ])
        QTest.qWait(25)  # The first batch of rows is created on the next event loop turn.
    group = [g for g in page.findChildren(SettingsGroup) if g.toggle][index]
    scroll = window._page_scroll
    QApplication.processEvents()
    scroll.ensureWidgetVisible(group.toggle, 10, 120)
    QApplication.processEvents()
    monkeypatch.setattr("settings_window.motion.can_animate", lambda widget: True)
    panel = group._panel
    animation = panel.animation
    frames = []

    def geometry():
        revealed = 0 if panel.isHidden() else panel.height()
        return (group.y(), group.toggle.height(), group.height() - revealed, page.height() - revealed)

    class PaintProbe(QObject):
        def eventFilter(self, watched, event):
            # Sampling after the event loop settles misses the intermediate
            # paints that squeeze the header and move the surrounding cards.
            if event.type() == QEvent.Type.Paint:
                frames.append(geometry())
            return False

    initial = geometry()
    probe = PaintProbe()
    page.installEventFilter(probe)
    try:
        for expanded in (True, False):
            frames.clear()
            group.setExpanded(expanded)
            animation.pause()
            for step in (1, 2, 3, 4):
                fraction = step / 4 if expanded else 1 - step / 4
                animation.setCurrentTime(round(animation.duration() * fraction))
                QTest.qWait(5)
            assert len(frames) >= 3
            assert set(frames) == {initial}
    finally:
        page.removeEventFilter(probe)


def test_connection_pages_retain_separate_drafts_across_navigation_and_import(window, tmp_path):
    window._on_nav_selected("companion")
    QApplication.processEvents()
    window._companion_name.setText("Studio")
    window._companion_port.setText("40014")
    route = window._companion_tts_route
    route.setCurrentIndex(route.findData("both"))
    assert window._companion_status_timer.isActive()

    window._on_nav_selected("chat_integration")
    QApplication.processEvents()
    assert not window._companion_status_timer.isActive()
    window._chat_integration_token_input.setText("sample-http-token")
    window._napcat_token_input.setText("sample-qq-token")
    window._chat_integration_port_input.setText("40013")
    window._napcat_reply_private.setChecked(False)
    window._napcat_private_retention_days_spin.setValue(45)
    assert window._save_chat_integration_config(show_info=False)
    saved = ConfigManager(tmp_path / "settings.json")
    assert saved.get("chat_integration_port") == 40013
    assert saved.get("napcat_reply_private") is False
    assert saved.get("napcat_private_retention_days") == 45
    assert saved.get("companion_port") != 40014

    # Import refreshes hidden settings too, while credentials stay local.
    patch = {"chat_integration_port": 40113, "napcat_save_policy": "private_only"}
    window._cfg.update(patch)
    window._refresh_after_data_import(SimpleNamespace(sections={DATA_CATEGORY_CHAT}, patch=patch))
    assert window._chat_integration_endpoint_input.text() == "http://127.0.0.1:40113/chat-events"
    assert window._napcat_save_policy_combo.currentData() == "private_only"
    assert window._chat_integration_token_input.text() == "sample-http-token"
    assert window._napcat_token_input.text() == "sample-qq-token"

    window._on_nav_selected("companion")
    QApplication.processEvents()
    assert window._companion_status_timer.isActive()
    assert window._companion_name.text() == "Studio"
    assert window._companion_port.text() == "40014"
    assert route.currentData() == "both"
    assert window._save_companion_config(show_info=False)
    saved = ConfigManager(tmp_path / "settings.json")
    assert saved.get("companion_port") == 40014
    assert saved.get("companion_tts_routing") == "both"
    assert saved.get("companion_enabled") is False


def test_pov_avatar_choices_keep_their_position_and_readable_marks(window):
    window._on_nav_selected("pov")
    QApplication.processEvents()
    choices = window._avatar_color_btns
    assert len(choices) == 8
    positions = [button.geometry() for button in choices]
    for button in choices:
        QTest.keyClick(button, Qt.Key.Key_Space)
        QApplication.processEvents()
        assert [b.geometry() for b in choices] == positions
        assert [b for b in choices if b.isChecked()] == [button]
        color = QColor(button.property("avatar_color"))
        ink = swatch_ink(color)
        low, high = sorted((relative_luminance(color), relative_luminance(QColor(ink))))
        assert (high + 0.05) / (low + 0.05) >= 4.5
        assert f"color: {ink}" in button.styleSheet()
        assert f"color: {ink}" in window._user_avatar_preview.styleSheet()


def test_compact_preview_presets_and_reset_survive_save_until_apply(window, tmp_path):
    window._on_nav_selected("compact_window")
    assert len(window._compact_bg_color_btns) == 9
    assert len(window._compact_text_color_btns) == 7
    window._compact_bg_color_btns[-1].click()
    window._compact_text_color_btns[1].click()
    assert not window._compact_contrast_hint.isHidden()
    window._compact_window_font_size_slider.setValue(19)
    assert "19px" in window._compact_window_preview.styleSheet()
    window._compact_auto_hide_enabled.setChecked(False)
    window._compact_auto_hide_seconds_input.setValue(450)
    window._ai_status_port_enabled.setChecked(False)
    assert window._ai_status_token_input.isEnabled() and window._ai_status_port_input.isEnabled()
    assert window._ai_status_token_input.contextMenuPolicy() == Qt.ContextMenuPolicy.DefaultContextMenu
    window._ai_status_port_input.setValue(46001)
    window._ai_status_port_enabled.setChecked(True)
    window._reset_compact_window_config()
    assert window._save_compact_window_config(show_info=False)
    token = window._ai_status_token_input
    assert token.text() and token.echoMode() == QLineEdit.EchoMode.Password
    assert window._ai_status_copy_btn.isEnabled()
    assert window._compact_window_reset_position_pending
    updates = []
    window.settings_changed.connect(updates.append)
    window._apply_btn.click()
    assert updates[-1]["compact_ai_window_reset_position"]
    assert not window._compact_window_reset_position_pending
    saved = ConfigManager(tmp_path / "settings.json")
    assert saved.get("ai_status_token") == token.text()
    assert saved.get("ai_status_port") == 46001
    assert saved.get("compact_ai_window_auto_hide_seconds") == 450
    assert saved.get("compact_ai_window_font_size") == 19
    assert saved.get("compact_ai_window_opacity") == 44


class _Models(QObject):
    finished = Signal(object)


def test_model_lists_can_be_reused_independently_and_empty_response_is_visible(window):
    window._on_nav_selected("llm")

    def fetched(target, models):
        worker = window._fetch_worker = _Models(window)
        worker._bandori_target_input = target
        worker.finished.connect(window._on_models_fetched)
        worker.finished.emit(models)

    main, aux = window._llm_model_id, window._llm_aux_model_id
    fetched(main, ["first", "second"])
    fetched(aux, ["auxiliary"])
    window._llm_primary_model_list_layout.itemAt(0).widget().click()
    assert main.text() == "first" and window._llm_primary_model_scroll.isVisible()
    window._llm_aux_model_list_layout.itemAt(0).widget().click()
    window._llm_primary_model_list_layout.itemAt(1).widget().click()
    assert (main.text(), aux.text()) == ("second", "auxiliary")
    fetched(main, [])
    assert window._llm_primary_model_scroll.isHidden()
    assert window._llm_primary_model_combo_label.text() == tr("SettingsWindow.llm_models_empty")
    assert main.text() == "second"


@pytest.fixture
def local_model_listing():
    from tests.native_llm import fixture, plain

    reply = plain({"data": [{"id": "test"}, None, {"id": 7}]})
    with fixture(*([reply] * 6)) as (port, requests):
        yield f"http://127.0.0.1:{port}", requests


def test_model_results_follow_main_and_inherited_auxiliary_credentials(window, local_model_listing):
    from settings_window.workers import FetchModelsWorker

    base, requests = local_model_listing
    window._on_nav_selected("llm")
    window._llm_api_url.setText(base + "/v1")
    window._llm_api_key.setText("first")
    window._llm_aux_api_url.clear()
    window._llm_aux_api_key.clear()

    def fetch(target, before_delivery=None):
        window._fetch_models(target)
        worker = window._fetch_worker
        assert worker.wait(3000)
        if before_delivery:
            before_delivery()
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert window._fetch_worker is None
        assert not window.findChildren(FetchModelsWorker)

    fetch(window._llm_aux_model_id, lambda: window._llm_api_key.setText("second"))
    assert not window._llm_aux_model_list_layout.count()
    fetch(window._llm_model_id, lambda: window._on_nav_selected("behavior"))
    assert not window._llm_primary_model_list_layout.count()
    window._on_nav_selected("llm")
    window._llm_aux_api_url.setText(base + "/aux/v1")
    window._llm_aux_api_key.setText("independent")
    fetch(window._llm_aux_model_id)
    for _ in range(3):
        fetch(window._llm_model_id)
    window._llm_api_key.setText("third")
    assert not window._llm_primary_model_list_layout.count()
    assert window._llm_aux_model_list_layout.itemAt(0).widget().text() == "test"
    assert window._llm_aux_model_list_layout.count() == 2  # One valid item and a spacer.
    assert [path for path, _, _ in requests] == ["/v1/models"] * 2 + ["/aux/v1/models"] + ["/v1/models"] * 3
    assert [headers["Authorization"] for _, headers, _ in requests] == [
        "Bearer first", "Bearer second", "Bearer independent", "Bearer second", "Bearer second", "Bearer second"
    ]


def test_network_worker_outlives_its_result_and_is_released_only_on_thread_exit(window, monkeypatch):
    from threading import Event
    from shiboken6 import isValid
    from settings_window.workers import FetchModelsWorker

    window._on_nav_selected("llm")
    window._llm_api_url.setText("https://example.invalid/v1")
    window._llm_api_key.setText("test")
    sent, release = Event(), Event()

    def slow_cleanup(worker):
        worker.finished.emit(["first"])
        sent.set()
        release.wait(5)

    monkeypatch.setattr(FetchModelsWorker, "run", slow_cleanup)
    window._fetch_models()
    worker = window._fetch_worker
    try:
        assert sent.wait(3)
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert window._fetch_worker is None
        assert worker in window._settings_threads and worker.isRunning()
        assert not window._cleanup_workers() and worker.cancelled()
    finally:
        release.set()
        assert worker.wait(3000)
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(worker)
    assert not window._settings_threads and window._cleanup_workers()


def test_profile_deletion_requires_confirmation(window, tmp_path, monkeypatch):
    window._on_nav_selected("llm")
    window._llm_profile_group.setExpanded(True)
    original_names = [p["name"] for p in window._normalized_llm_api_profiles()]
    window._llm_api_profile_name.setText("Trial")
    assert window._save_llm_api_profile()
    answers = iter((0, 1))

    def respond(dialog):
        assert any("Trial" in label.text() for label in dialog.findChildren(QLabel))
        return next(answers)

    monkeypatch.setattr(MessageBoxBase, "exec", respond)
    window._confirm_llm_api_profile_delete()
    assert ConfigManager(tmp_path / "settings.json").get("llm_active_api_profile") == "Trial"
    window._confirm_llm_api_profile_delete()
    saved = ConfigManager(tmp_path / "settings.json")
    assert not saved.get("llm_active_api_profile")
    assert [p["name"] for p in saved.get("llm_api_profiles")] == original_names


def test_collapsed_settings_round_trip_with_profile_and_api_modes(window, tmp_path):
    window._on_nav_selected("llm")
    assert window._llm_api_key.echoMode() == window._llm_aux_api_key.echoMode() == QLineEdit.EchoMode.Password
    window._llm_api_url.setText("https://example.invalid/v1/chat/completions")
    window._llm_api_mode.setCurrentIndex(1)
    assert window._llm_api_url_hint.text() == tr("SettingsWindow.llm_api_url_hint_responses_fallback")
    window._llm_api_url.setText("https://api.openai.com/v1/responses")
    assert window._llm_api_url_hint.text() == tr("SettingsWindow.llm_api_url_hint_responses")
    window._llm_model_id.setText("test-main")
    window._llm_aux_model_id.setText("test-aux")
    window._llm_web_search_enabled.setChecked(True)
    engine = window._llm_web_search_engine
    assert {engine.itemData(i) for i in range(engine.count())} == {"bing", "bing_cn", "google", "baidu", "duckduckgo"}
    engine.setCurrentIndex(engine.findData("duckduckgo"))
    window._llm_web_fetch_enabled.setChecked(True)
    window._llm_auto_continue_enabled.setChecked(False)
    assert window._llm_auto_continue_max_turns.isEnabled()
    window._llm_auto_continue_max_turns.setValue(13)
    window._llm_custom_system_prompt.setPlainText("preserve draft")
    window._llm_chat_history_message_limit.setValue(65)
    window._llm_compact_history_message_limit.setValue(29)
    window._llm_api_profile_name.setText("Trial")
    assert window._save_llm_api_profile()
    assert "Trial" in window._llm_profile_group.summary.text()
    window._on_nav_selected("quality")
    window._live2d_scale_slider.setValue(175)
    window._opacity_slider.setValue(58)
    window._apply_btn.click()
    saved = ConfigManager(tmp_path / "settings.json")
    for key, expected in {
        "llm_api_mode": "responses", "llm_model_id": "test-main", "llm_aux_model_id": "test-aux",
        "llm_web_search_engine": "duckduckgo", "llm_web_fetch_enabled": True,
        "llm_chat_history_message_limit": 65, "llm_compact_history_message_limit": 29,
        "llm_auto_continue_max_turns": 13, "llm_custom_system_prompt": "preserve draft",
        "live2d_scale": 175, "opacity": 0.58,
    }.items():
        assert saved.get(key) == expected, key
