import copy
import json
import os
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QRect
from PySide6.QtWidgets import QApplication

from bandori_ui.native_pet_services import NativePetServices
from bandori_core.owned_processes import OwnedProcesses


class Config:
    def __init__(self, data):
        self.data = data
        self.saved = 0

    def get(self, key, default=None):
        return self.data.get(key, default)

    def load(self):
        pass

    def set(self, key, value):
        self.data[key] = value

    def save(self, *, patch=None):
        self.data.update(patch or {})
        self.saved += 1
        return True


@pytest.fixture
def services(monkeypatch):
    # Other desktop tests create widgets in this interpreter. Qt cannot
    # promote a QCoreApplication to QApplication once it has been created.
    if not os.getenv("QT_QPA_PLATFORM"):
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(NativePetServices, "_connect_plugins", lambda *args: None)
    cfg = Config({"models": [{"character": "kasumi", "costume": "live_default", "default_motion": "idle", "pet_mode": "live2d"}], "secret_key": "preserve"})
    broadcast = Mock()
    service = NativePetServices(app, cfg, Mock(), broadcast, Mock(), OwnedProcesses())
    service.configure_models(copy.deepcopy(cfg.get("models")))
    yield service, cfg, broadcast
    service.close()
    service.deleteLater()


def test_native_placement_updates_only_the_target_models_geometry(services):
    service, cfg, _ = services
    service.handle_event({"character": "kasumi", "costume": "live_default", "event": "placement", "data": {"x": -120, "y": 90, "width": 400, "height": 650}})
    assert cfg.data["models"][0]["window_x"] == -120
    assert cfg.data["models"][0]["default_motion"] == "idle"
    assert cfg.data["secret_key"] == "preserve"
    assert cfg.saved == 1


def test_display_reset_centers_native_pets_and_handles_missing_geometry(services, monkeypatch):
    service, _, broadcast = services
    screen = Mock()
    screen.devicePixelRatio.return_value = 1.5
    screen.availableGeometry.return_value = QRect(0, 40, 1200, 800)
    monkeypatch.setattr("bandori_ui.native_pet_services.QGuiApplication.primaryScreen", lambda: screen)
    service.roles["kasumi"]["position"] = {"w": 300, "h": 600}
    service.roles["arisa"] = {"position": {"w": 300, "h": 600}}
    service.handle_line('SETTINGS\t{"reset_pet_positions":true}')
    commands = [json.loads(call.args[0].removeprefix("NATIVE_CONTROL\t")) for call in broadcast.call_args_list]
    assert commands == [
        {"character": "kasumi", "command": "position", "x": 714, "y": 360},
        {"character": "arisa", "command": "position", "x": 786, "y": 360},
    ]
    service.roles = {"kasumi": {}}
    service.handle_line('SETTINGS\t{"reset_pet_positions":true}')
    assert json.loads(broadcast.call_args.args[0].split("\t")[1]) == {"character": "kasumi", "command": "reset"}


def test_unknown_or_stale_costume_cannot_overwrite_saved_geometry(services):
    service, cfg, _ = services
    original = copy.deepcopy(cfg.data)
    service.handle_event({"character": "kasumi", "costume": "old", "event": "placement", "data": {"x": 200}})
    assert cfg.data == original
    assert cfg.saved == 0


def test_pixel_position_uses_its_own_saved_coordinates(services):
    service, cfg, _ = services
    cfg.data["models"][0].update(pet_mode="pixel", window_x=800)
    service.handle_event({"character": "kasumi", "costume": "live_default", "event": "placement", "data": {"x": 100, "y": 200}})
    assert cfg.data["models"][0]["pixel_window_x"] == 100
    assert cfg.data["models"][0]["window_x"] == 800


def test_single_role_without_models_keeps_pixel_placement_on_toggle(services, monkeypatch):
    service, cfg, _ = services
    cfg.data.update(models=[], character="kasumi", costume="live_default", pet_mode="pixel", window_x=20)
    service.handle_event({"character": "kasumi", "costume": "live_default", "event": "placement",
                          "data": {"pet_mode": "pixel", "x": 47, "y": 60}})
    send = Mock()
    monkeypatch.setattr("bandori_core.ipc_bus.send_ipc_message", send)
    service._toggle_pixel("kasumi")
    model = json.loads(send.call_args.args[0].split("\t", 1)[1])["models"][0]
    assert model["window_x"] == 20
    assert model["pixel_window_placement"]["x"] == 47
    assert model["pet_mode"] == "live2d"


def test_outgoing_pixel_position_after_switch_uses_event_mode(services):
    service, cfg, _ = services
    service.handle_event({"character": "kasumi", "costume": "live_default", "event": "placement",
                          "data": {"pet_mode": "pixel", "x": 40, "y": 50}})
    model = cfg.data["models"][0]
    assert model["pixel_window_placement"] == {"x": 40, "y": 50}
    assert "window_x" not in model
    assert model["pet_mode"] == "live2d"


def test_pixel_switch_sends_patch_without_mutating_controller_snapshot(services, monkeypatch):
    service, cfg, _ = services
    send = Mock()
    monkeypatch.setattr("bandori_core.ipc_bus.send_ipc_message", send)
    original = copy.deepcopy(cfg.data)
    service._toggle_pixel("kasumi")
    patch = json.loads(send.call_args.args[0].split("\t", 1)[1])
    assert patch["models"][0]["pet_mode"] == "pixel"
    assert cfg.data == original


def test_native_overlay_can_be_enabled_without_an_external_chat_event(services, monkeypatch):
    service, _, _ = services
    overlay = Mock()
    monkeypatch.setattr(service, "_ensure_overlay", lambda char: overlay)
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":true}')
    overlay.apply_compact_setting.assert_called_once_with(True)


def test_import_notification_reconfigures_existing_native_overlay(services, monkeypatch):
    service, cfg, _ = services
    cfg.set("compact_ai_window_enabled", True)
    overlay = Mock()
    monkeypatch.setattr(service, "_ensure_overlay", lambda char: overlay)
    service.handle_line('SETTINGS\t["llm_custom_system_prompt","compact_ai_window_enabled"]')
    overlay.apply_compact_setting.assert_called_once_with(True)


def test_music_settings_only_manage_service_and_never_send_scales(services, monkeypatch):
    service, cfg, broadcast = services
    cfg.data["music_bounce_enabled"] = True
    running = Mock()
    monkeypatch.setattr(service._music, "set_running", running)
    service.handle_line('SETTINGS\t{"music_bounce_enabled":true}')
    running.assert_called_with(True)
    broadcast.reset_mock()
    for _ in range(100):
        QCoreApplication.processEvents()
    broadcast.assert_not_called()
    assert not hasattr(service, "_timer")
    assert service.rust_radial.child is None
    service.handle_line('SETTINGS\t{"music_bounce_enabled":false}')
    running.assert_called_with(False)


def test_all_paused_roles_stop_shared_service_and_one_resuming_restarts_it(services, monkeypatch):
    service, cfg, _ = services
    cfg.data["music_bounce_enabled"] = True
    running = Mock()
    monkeypatch.setattr(service._music, "set_running", running)
    service.roles["other"] = {"character": "other", "music_active": True}
    def activity(char, active):
        service.handle_event({"character": char, "costume": "live_default", "event": "music_active", "data": {"active": active}})
    activity("kasumi", False)
    running.assert_called_with(True)
    activity("other", False)
    running.assert_called_with(False)
    activity("kasumi", True)
    running.assert_called_with(True)


def test_music_source_changes_use_reliable_control_lane(services):
    from bandori_core.ipc_bus import is_control_ipc_line, is_reliable_ipc_line
    service, _, broadcast = services
    service._music_source_changed("session-level.shm")
    line = broadcast.call_args.args[0]
    assert is_control_ipc_line(line) and is_reliable_ipc_line(line)
    assert json.loads(line.split("\t", 1)[1]) == {"path": "session-level.shm"}


def test_menu_relay_preserves_the_native_click_monitor(services, monkeypatch):
    service, _, _ = services
    show = Mock()
    monkeypatch.setattr(service.rust_radial, "show", show)
    position = {"x": 2720, "y": 600, "coordinate_space": "native_physical",
                "screen_name": "secondary", "screen_geometry": [1920, 0, 2560, 1440]}
    service.show_menu("kasumi", position)
    char, payload = show.call_args.args
    assert char == "kasumi"
    assert {key: payload[key] for key in position} == position


def test_menu_supplies_chat_context_from_role_and_only_hooks_subscribers(services, monkeypatch):
    service, _, _ = services
    service.roles["香澄"] = {"position": {"x": -1620, "y": 11, "w": 220, "h": 431}}
    show = Mock()
    monkeypatch.setattr(service.rust_radial, "show", show)
    plugins = service._plugins = Mock()
    plugins.contributions.list.return_value = []
    service._radial_plugins = service._radial_bridge = Mock()
    for subscriptions in ([], [Mock()]):
        plugins.events.subscriptions.return_value = subscriptions
        service.show_menu("香澄", {"x": 0, "y": 10, "chat": {"group_characters": ["forged"]}})
        plugins.events.subscriptions.assert_called_with("radial.action.before")
        assert show.call_args.args[1]["chat"] == {
            "pet": [-1620, 11, 220, 431], "group_characters": ["kasumi", "香澄"], "hook": bool(subscriptions),
        }
    service._show_payload({"character_id": "香澄", "items": [{"action": "motion"}]})
    assert "chat" not in show.call_args.args[1]


def test_chat_approval_stays_in_current_rust_menu_after_plugin_dispatch(services):
    from bandori_core.native_radial import Session

    service, _, _ = services
    plugins = service._plugins = Mock()
    service.open_chat = Mock()
    service.rust_chat.open_chat = Mock()
    menu = service.rust_radial.child = Mock()
    session = Session(7, {"chat", "motion"}, opened=True, acted=True)
    menu.sessions = {"kasumi": session}
    plugins.dispatch_event.return_value = {"cancelled": True}
    service.menu_action("kasumi", "chat", session)
    menu.post.assert_not_called()
    plugins.dispatch_event.return_value = {"payload": {"action": "chat", "character": "other"}}
    # The animation may finish in the plugin's nested event loop.
    session.closed = True
    service.menu_action("kasumi", "motion", session)
    menu.post.assert_called_once_with(
        "CHAT", character_id="kasumi", request_id=7,
        chat={"pet": [100, 100, 400, 500], "group_characters": ["kasumi"], "hook": False},
    )
    menu.sessions["kasumi"] = Session(8, {"chat"})
    service.menu_action("kasumi", "chat", session)
    assert menu.post.call_count == 1
    service.open_chat.assert_not_called()
    service.rust_chat.open_chat.assert_not_called()


def test_screen_target_requires_matching_presented_instance(services):
    service, cfg, _ = services
    def event(kind, instance, **data):
        service.handle_event(dict(event=kind, character="kasumi", costume="live_default", instance=instance, data=data))
    def position(instance):
        service.handle_line("PEER_POS\t"+json.dumps(dict(character="kasumi",instance=instance,x=-10,y=0,w=280,h=350)))
    event("ready","a",headless=True);position("a")
    assert service.screen_character(False) == ""
    event("ready","b");event("presentation","a",visible=True);position("a")
    assert not service.screen_character(False)
    event("presentation","b",visible=True,pressed=True);position("b")
    assert service.screen_character(False)=="kasumi" and service.screen_busy("kasumi")
    changes = Mock()
    service.screen_conditions_changed.connect(changes)
    event("presentation","b",visible=True,pressed=True)
    changes.assert_not_called()
    event("presentation","b",visible=True,pressed=False)
    changes.assert_called_once_with()
    assert not service.screen_busy("kasumi") and service.screen_instance("kasumi")=="b"
    cfg.data.update(screen_awareness_character_mode="fixed",screen_awareness_character="other")
    assert service.screen_character(False) == ""
    event("presentation","b",visible=False)
    assert not service.screen_instance("kasumi")
    service.handle_line('PEER_OFFLINE\t{"character":"kasumi"}')
    assert not service.screen_instance("kasumi")


def test_failed_service_launch_releases_menu_channels_and_chat(services, monkeypatch, tmp_path, capsys):
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue
    service, _, _ = services
    names = []
    def missing(key):
        names.append(key)
        return str(tmp_path / "missing-radial"), []
    monkeypatch.setattr("bandori_ui.native_pet_services.app_base_dir", lambda: tmp_path)
    monkeypatch.setattr("bandori_core.native_radial.program_and_args", missing)
    monkeypatch.setattr("bandori_core.native_chat.program_and_args", lambda *_args, **_kwargs: (str(tmp_path / "missing"), []))
    failures = []
    service.rust_chat.launch_failed.connect(failures.append)
    radial_failures = []
    service.rust_radial.launch_failed.connect(radial_failures.append)
    service.handle_line("OPEN_CHAT\tkasumi")
    service.handle_event(dict(character="kasumi", costume="live_default", event="context_menu", data={}))
    if service.rust_chat.chat:
        assert not service.rust_chat.chat.process.waitForStarted(2000)
    if service.rust_radial.child:
        assert not service.rust_radial.child.process.waitForStarted(2000)
    assert service.rust_chat.chat is None and service.rust_radial.child is None and not hasattr(service, "_timer")
    assert len(failures) == 1 and "missing" in failures[0]
    assert len(radial_failures) == 1 and "missing-radial" in radial_failures[0]
    with pytest.raises(RuntimeError):
        SharedMemoryLineQueue.attach(names[0])
    assert capsys.readouterr().err.count("Cannot start ") == 2


def test_missing_chat_host_reports_once_and_leaves_no_overlay(services, monkeypatch, tmp_path, capsys):
    service, cfg, _ = services
    monkeypatch.setenv("BANDORI_RUST_CHAT_EXE", str(tmp_path / "missing"))
    failures = []
    service.rust_chat.launch_failed.connect(failures.append)
    cfg.set("compact_ai_window_enabled", True)
    service.handle_line("OPEN_CHAT\tkasumi")
    service.handle_line('SETTINGS\t{"compact_ai_window_enabled":true}')
    service.handle_event(dict(character="kasumi", costume="live_default", event="ready", instance="pet"))
    service.handle_line('CHAT_EVENT\t{"character":"kasumi","text":"offline"}')
    cfg.set("compact_ai_window_auto_hide", True)
    service._on_pet_hover("kasumi", True)
    service.roles["kasumi"].update(visible=True, position={"instance": "pet", "w": 100, "h": 120})
    assert service.present_screen({"character": "kasumi", "instance": "pet"}, "offline") == "presentation_failed"
    assert service.rust_chat.chat is service.rust_chat.compact is None
    assert not service._overlays
    assert len(failures) == 1 and "BANDORI_RUST_CHAT_EXE" in failures[0]
    assert capsys.readouterr().err.count("BANDORI_RUST_CHAT_EXE") == 1


def _external_service_quit(directory, late_chat):
    """Exercise the real OPEN_CHAT and native context-menu routes in an isolated Qt app."""
    import sys
    import os
    import uuid
    from pathlib import Path
    from unittest.mock import patch
    from PySide6.QtCore import QProcess, QTimer
    from bandori_core import ipc_bus, native_radial
    from bandori_core.settings_bus import SettingsRelay
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue

    chat = """import json, sys
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QCoreApplication, QTimer
from tests.chat_peer import ChatPeer
from bandori_core.shared_memory_ipc import decode_ipc_envelope, make_peer_id
app = QCoreApplication([])
sub = ChatPeer(make_peer_id('chat'), 'kasumi')
late = sys.argv[2] == 'late'
if not late:
    assert sub.attach()
print(json.dumps(dict(kind='ready', compact=False)), flush=True)
if late:
    # Attach only after the initial broadcast, when the Rust control pipe closes.
    assert json.loads(input())['kind'] == 'shutdown'
    assert sub.attach()
seen = []
def poll():
    seen.extend(decode_ipc_envelope(raw).line for raw in sub.queues['control'].read_available())
    if 'SHUTDOWN' in seen:
        app.quit()
timer = QTimer()
timer.timeout.connect(poll)
timer.start(15)
app.exec()
for q in sub.queues.values():
    q.close()
assert seen == (['SHUTDOWN'] if late else ['SETTINGS\\t{\"fps\": 81}', 'SHUTDOWN']), seen
print('received SHUTDOWN', file=sys.stderr)
"""
    # Desktop CI uses the real binary. A queue peer exercises the same parent
    # lifecycle in the portable Python suite without a built Slint workspace.
    menu = """import json, sys
sys.path.insert(0, sys.argv[1])
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue
commands = SharedMemoryLineQueue.attach(sys.argv[2], start_at_tail=False)
print('READY', flush=True)
kind, raw = input().split('\\t', 1)
assert kind == 'CHAT_CONFIG' and json.loads(raw)['program'] == sys.executable
for wake in sys.stdin:
    assert wake.strip() == 'WAKE'
    line, = commands.read_available(max_messages=1)
    if line == 'EXIT':
        break
    assert line.startswith('SHOW\\t')
    print('ACK', flush=True)
else:
    raise AssertionError('missing EXIT')
commands.close()
"""
    original = native_radial.program_and_args
    def program(key):
        if os.environ.get("BANDORI_RUST_RADIAL_EXE"):
            return original(key)
        root = str(Path(__file__).resolve().parents[1])
        return sys.executable, ["-I", "-u", "-c", menu, root, key]
    chat_args = []
    def chat_program(args, *, compact=False):
        assert not compact
        chat_args.append(args)
        root = str(Path(__file__).resolve().parents[1])
        return sys.executable, ["-I", "-u", "-c", chat, root, "late" if late_chat else "ready"]
    app = QCoreApplication([])
    os.environ["BANDORI_PET_IPC_SERVER_NAME"] = "test-service-" + uuid.uuid4().hex
    router = ipc_bus.NativeRouter(ipc_bus.main_queue_paths(), "main", [])
    def broadcast(line, **kwargs):
        return router.publish(line, replay=True, **kwargs)
    relay = SettingsRelay(broadcast)
    assert relay.accept({"fps": 81}, lambda _: True, pytest.fail)
    def notify():
        broadcast("SHUTDOWN")
    owner = OwnedProcesses.for_application(
        app, lambda: owner.shutdown(notify, lambda: None, lambda: False, app.quit))
    processes, exits, at_close = [], [], []
    with patch.object(NativePetServices, "_connect_plugins", lambda *_: None), \
         patch("bandori_ui.native_pet_services.app_base_dir", return_value=Path(directory)), \
         patch("bandori_core.native_chat.app_base_dir", return_value=Path(directory)), \
         patch("bandori_core.native_chat.program_and_args", chat_program), \
         patch("bandori_core.native_chat_gateway.Gateway"), \
         patch("bandori_core.native_radial.program_and_args", program):
        service = NativePetServices(app, Config({}), Mock(), Mock(), Mock(), owner)
        service.handle_line("OPEN_CHAT\tkasumi")
        service.handle_event(dict(character="kasumi", event="context_menu", data={"x": 4, "y": 5}))
        state = service.rust_radial.child
        processes.extend([service.rust_chat.chat.process, state.process])
        observed_menu = SharedMemoryLineQueue.attach(state.commands.key, start_at_tail=False)
        try:
            for p in processes:
                if p is processes[0]:
                    assert service.rust_chat.chat.ready or p.waitForReadyRead(3000)
                    assert service.rust_chat.chat.ready
                else:
                    assert state.ready or p.waitForReadyRead(3000)
                    assert state.ready and not state.pending
                p.finished.connect(lambda code, status: exits.append((code, status)))
                for error in (QProcess.ProcessError.ReadError, QProcess.ProcessError.WriteError):
                    p.errorOccurred.emit(error)
            show, = observed_menu.read_available()
            assert show.startswith("SHOW\t") and json.loads(show.split("\t")[1])["character_id"] == "kasumi"
            direct, radial = chat_args
            assert direct[direct.index("--character") + 1] == "kasumi" and radial == []
            router.sync()
            assert bool(router.peers()) == (not late_chat)
            app.processEvents()
            assert service.rust_chat.chat.process is processes[0] and service.rust_radial.child is state
            def close():
                at_close.append((bool(service.rust_radial.child), bool(service.rust_chat.chat),
                                 state.commands.is_attached(), len(exits)))
                service.close()
            app.aboutToQuit.connect(close)
            QTimer.singleShot(0, app.quit)
            rc = owner.exit_code(app.exec())
            assert at_close == [(False, False, False, 2)], at_close
            assert exits == [(0, QProcess.ExitStatus.NormalExit)] * 2, exits
            assert observed_menu.read_available() == ["EXIT"]
            return rc
        finally:
            observed_menu.close()
            from shiboken6 import isValid
            for p in processes:
                if isValid(p) and p.state() != QProcess.ProcessState.NotRunning:
                    p.kill()
                    assert p.waitForFinished(2000)
            router.close()


@pytest.mark.parametrize("late", [False, True], ids=["ready-before-shutdown", "attach-after-shutdown"])
def test_external_quit_waits_for_service_chat_and_menu(tmp_path, late):
    import subprocess
    import os
    import sys
    result = subprocess.run([sys.executable, "-c",
        "import sys; from tests.test_native_pet_services import _external_service_quit as run; "
        "sys.exit(run(sys.argv[1], sys.argv[2] == 'late'))", str(tmp_path), "late" if late else "ready"],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "BANDORI_PET_PLUGIN_HOME": str(tmp_path / "plugins"),
             "BANDORI_PLUGIN_SAFE_MODE": "1", "BANDORI_PLUGIN_RPC_NAME": "", "BANDORI_PLUGIN_COMPONENT_TOKEN": ""})
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not result.stderr, result.stderr
    assert result.stdout.splitlines() == ["received SHUTDOWN"]
