import json
from pathlib import Path
from functools import partial
import time
from unittest.mock import Mock

import pytest

from bandori_core.config_manager import ConfigManager
from bandori_core.settings_bus import SettingsRelay
from bandori_core.settings_owner import apply_owner_settings


def _main_source() -> str:
    return Path("main.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("importing", [False, True], ids=["apply", "import"])
@pytest.mark.parametrize("change,active,expected", [
    ({"models": [{"character": "a", "costume": "b", "path": "one", "window_x": 12}]}, True, False),
    ({"models": [{"character": "a", "costume": "b", "path": "one", "pet_mode": "pixel"}]}, True, False),
    ({"models": [{"character": "a", "costume": "b", "path": "two"}]}, True, True),
    ({"character": "z", "costume": "b"}, True, True),
    ({"vsync": False}, True, True),
    ({"vsync": False}, False, False),
])
def test_owner_relaunches_only_for_committed_runtime_change(tmp_path, importing, change, active, expected):
    path = tmp_path / "config.json"
    cfg = ConfigManager(path)
    original = {"character": "a", "costume": "b", "path": "one"}
    assert cfg.save(patch={"character": "a", "costume": "b", "models": [original], "vsync": True})
    running = {"char": "a", "costume": "b"}
    launches = []
    def launch(*, persist_config):
        assert not persist_config
        committed = ConfigManager(path)
        launches.append((running["char"], committed.get("models")[0]["path"], committed.get("vsync")))
    owner = partial(apply_owner_settings, cfg, pet_window_ref=running, active=lambda: active, relaunch=launch)
    relay = SettingsRelay(lambda *_args, **_kwargs: None)
    paid = Mock()
    def submit():
        op = f"import:{time.perf_counter_ns()}:test" if importing else str(time.perf_counter_ns())
        return relay.accept(dict(change, screen_settings_operation=op, llm_custom_system_prompt="import-only"),
                            owner, paid, apply_import=partial(owner, importing=True))
    before = path.read_bytes()
    path.write_bytes(b"[]")  # Owner cannot merge; fail before any runtime effect.
    assert not submit()
    path.write_bytes(before)
    assert not launches and running == {"char": "a", "costume": "b"}
    assert submit() and submit()  # No second restart when the same values are already in effect.
    assert launches == ([(change.get("character", "a"), change.get("models", [original])[0]["path"],
                          change.get("vsync", True))] if expected else [])
    assert (ConfigManager(path).get("llm_custom_system_prompt") == "import-only") == importing
    paid.assert_not_called()


def test_theme_persists_before_broadcast_and_failed_update_is_not_published(tmp_path):
    path = tmp_path / "config.json"
    cfg = ConfigManager(path)
    assert cfg.save(patch={"revue_theme": False})
    broadcasts = []

    def publish(line, **_kwargs):
        payload = json.loads(line.removeprefix("SETTINGS\t"))
        broadcasts.append((payload, ConfigManager(path).get("revue_theme")))

    relaunch = Mock()
    owner = partial(apply_owner_settings, cfg, pet_window_ref={}, active=lambda: True, relaunch=relaunch)
    relay = SettingsRelay(publish)
    assert relay.accept({"revue_theme": True}, owner, None)
    assert broadcasts == [({"revue_theme": True}, True)]
    last_update = relay.latest_settings_line
    committed = path.read_bytes()
    assert not relay.accept({"revue_theme": 1, "vsync": False}, owner, None)
    assert path.read_bytes() == committed

    path.write_bytes(b"[]")  # Invalid root prevents the owner from merging the patch.
    assert not relay.accept({"revue_theme": False}, owner, None)
    assert path.read_bytes() == b"[]"
    assert cfg.get("revue_theme") is True
    assert relay.latest_settings_line == last_update
    assert broadcasts == [({"revue_theme": True}, True)]

    path.write_bytes(committed)
    assert relay.accept({"revue_theme": False, "fps": 60}, owner, None)
    assert broadcasts[1:] == [({"revue_theme": False, "fps": 60}, False)]
    assert ConfigManager(path).get("fps") == 60
    relaunch.assert_not_called()


@pytest.mark.parametrize("quit_during_restart", [False, True], ids=["old-exits-first", "quit-new-exits-first"])
def test_import_restart_keeps_both_generations_until_actual_exit(tmp_path, quit_during_restart):
    import sys
    from PySide6.QtCore import QEventLoop, QProcess, QTimer
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from bandori_core.owned_processes import OwnedProcesses

    # Control when each real child honors retirement, independent of OS TERM semantics.
    class Pet(QProcess):
        def terminate(self):
            self.write(b"retire\n")

    app = QApplication.instance() or QApplication([])
    owner = OwnedProcesses()
    running, processes, receipts = {}, [], []
    cfg = ConfigManager(tmp_path / "config.json")
    assert cfg.save(patch={"vsync": True})

    def launch(*, persist_config):
        old = running.get("process")
        p = Pet()
        processes.append(p)
        p.setProgram(sys.executable)
        p.setArguments(["-I", "-u", "-c",
            "import sys; cmd = input(); "
            "print(cmd, file=sys.stderr); "
            "assert cmd != 'retire' or input() == 'release'"])
        logs = bytearray()
        def finished(child):
            receipts.append((child, child.state(), logs.decode().splitlines()))
            if running.get("process") is child:
                running.pop("process")
        running["process"] = p
        owner.start(p, finished, lambda child: logs.extend(bytes(child.readAllStandardError())))
        assert p.waitForStarted(2000)
        if old is not None:
            owner.retire(old)

    try:
        launch(persist_config=False)
        old = running["process"]
        assert apply_owner_settings(cfg, {"vsync": False}, running, active=lambda: True,
                                    relaunch=launch, importing=True)
        new = running["process"]
        assert new.processId() != old.processId() and old.state() == QProcess.ProcessState.Running
        old.errorOccurred.emit(QProcess.ProcessError.WriteError)
        app.processEvents()
        assert not receipts
        if quit_during_restart:
            # The current child exits first. The detached generation still gates application exit.
            loop = QEventLoop()
            owner._hard_exit = loop.quit  # Never exit the pytest host; the hard deadline has its own subprocess test.
            at_exit = []
            def drained():
                at_exit.extend(receipts)
                loop.quit()
            owner.shutdown(lambda: new.write(b"new-finished\n"), lambda: None, lambda: False, drained)
            assert new.waitForFinished(2000)
            assert "process" not in running and old.state() == QProcess.ProcessState.Running
            QTimer.singleShot(100, old, lambda: old.write(b"release\n"))
            loop.exec()
            assert owner.exit_code(0) == 0
            assert at_exit == [(new, QProcess.ProcessState.NotRunning, ["new-finished"]),
                               (old, QProcess.ProcessState.NotRunning, ["retire"])]
        else:
            old.write(b"release\n")
            assert old.waitForFinished(2000)
            assert receipts == [(old, QProcess.ProcessState.NotRunning, ["retire"])]
            assert running["process"] is new and new.state() == QProcess.ProcessState.Running
            new.write(b"new-finished\n")
            assert new.waitForFinished(2000)
            assert receipts[1:] == [(new, QProcess.ProcessState.NotRunning, ["new-finished"])]
            assert "process" not in running
    finally:
        for p in processes:
            if isValid(p) and p.state() != QProcess.ProcessState.NotRunning:
                p.kill()
                assert p.waitForFinished(2000)


def test_opening_settings_does_not_rescan_models_in_the_main_process():
    source = _main_source()
    launch_block = source.split("    def launch_settings_process(", 1)[1].split(
        "    from bandori_ui.native_pet_services import", 1
    )[0]

    assert "mgr = ModelManager()" not in launch_block
    assert "mgr.rescan()" not in launch_block
    assert "first_run_wizard = bool(show_launch)" in launch_block


def _settings_child(lane, ingress, commands, *, wizard):
    import json
    import sys
    from PySide6.QtCore import QProcess
    child = """import sys, json
sys.path.insert(0, sys.argv[1])
from bandori_core.shared_memory_ipc import SharedMemoryLineQueue
from bandori_core.settings_bus import SettingsSender
lane = SharedMemoryLineQueue.attach(sys.argv[2])
sender = SettingsSender({'reliable_inbound': lane}, sys.argv[3])
for available, line in json.loads(sys.argv[4]):
    sender.attach = lambda _: available
    sender.send(line)
lane.close()
"""
    p = QProcess()
    peer = ingress.bind(p, first_run=wizard)
    p.setProgram(sys.executable)
    p.setArguments(["-I", "-u", "-c", child, str(Path(__file__).resolve().parents[1]),
                    lane.key, peer, json.dumps(commands)])
    return p


@pytest.fixture
def settings_lane():
    from uuid import uuid4
    from bandori_core.shared_memory_ipc import SharedMemoryLineQueue
    q = SharedMemoryLineQueue.create("settings-generation-" + uuid4().hex)
    try:
        yield q
    finally:
        q.close()


def _read_settings_lane(lane, ingress):
    from bandori_core.shared_memory_ipc import decode_ipc_envelope
    batch = lane.read_available()
    for raw in batch:
        envelope = decode_ipc_envelope(raw)
        ingress.receive(envelope.line, envelope.sender_id)
    return bool(batch)


def test_replaced_settings_cannot_commit_or_relaunch_via_either_transport(tmp_path, settings_lane):
    import json
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from bandori_core.settings_bus import SettingsIngress, SettingsSender
    from bandori_core.shared_memory_ipc import make_peer_id

    app = QApplication.instance() or QApplication([])
    cfg = ConfigManager(tmp_path / "config.json")
    assert cfg.save(patch={"language": "en"})
    running, models, quits = {}, [], []
    relay = SettingsRelay(lambda *_args, **_kw: None)
    def dispatch(line, peer):
        if line.startswith("MODEL\t"):
            _, char, costume = line.split("\t")
            apply_owner_settings(cfg, {"character": char, "costume": costume}, running,
                                 active=lambda: True,
                                 relaunch=lambda **_: models.append((cfg.get("character"), cfg.get("costume"))))
        elif line.startswith("SETTINGS\t"):
            relay.accept(json.loads(line.partition("\t")[2]), lambda patch: cfg.save(patch=patch),
                         pytest.fail, peer)
    ingress = SettingsIngress(dispatch, lambda: _read_settings_lane(settings_lane, ingress), lambda: quits.append(True))
    # Delay A's pipe and finished notifications until the owner has replaced A by B.
    a = _settings_child(settings_lane, ingress, [
        (True, 'SETTINGS\t{"language":"ja"}'), (True, "MODEL\told-queue\tx"),
        (False, 'SETTINGS\t{"language":"zh"}'), (False, "MODEL\told-pipe\tx")], wizard=True)
    a.readyReadStandardOutput.connect(lambda: ingress.read_stdout(a), Qt.ConnectionType.QueuedConnection)
    a.finished.connect(lambda *_: ingress.finished(a), Qt.ConnectionType.QueuedConnection)
    a.start()
    assert a.waitForFinished(3000) and a.exitCode() == 0 and not bytes(a.readAllStandardError())
    b = _settings_child(settings_lane, ingress, [
        (True, 'SETTINGS\t{"fps":88}'), (False, "MODEL\tcurrent\ty")], wizard=False)
    # A's queued completion cannot detach B. Other real publishers still use the ordinary lane.
    app.processEvents()
    sender = SettingsSender({"reliable_inbound": settings_lane}, make_peer_id("oneshot"), attach=lambda _: True)
    sender.send('SETTINGS\t{"opacity":0.75}')
    from bandori_core.owned_processes import OwnedProcesses
    owner = OwnedProcesses()
    owner.start(b, ingress.finished, stdout=ingress.read_stdout)
    assert b.waitForFinished(3000) and b.exitCode() == 0 and not bytes(b.readAllStandardError())
    committed = ConfigManager(tmp_path / "config.json")
    assert (committed.get("language"), committed.get("fps"), committed.get("opacity")) == ("en", 88, 0.75)
    assert models == [("current", "y")] and not quits
    assert ingress.process is None


@pytest.mark.parametrize("launch,nested", [(True, False), (True, True), (False, False)],
                         ids=["tail-launch", "finished-inside-dispatch", "abandoned-wizard"])
def test_finished_first_run_drains_published_tail_before_exit_decision(settings_lane, launch, nested):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from bandori_core.settings_bus import SettingsIngress
    app = QApplication.instance() or QApplication([])
    selected, launches, quits = [], [], []
    def dispatch(line, _peer):
        if line.startswith("MODEL\t"):
            selected[:] = line.split("\t")[1:]
            if nested:
                app.processEvents()  # The current batch already owns LAUNCH; it is no longer in the ring.
        elif line == "LAUNCH":
            launches.append(tuple(selected))
    ingress = SettingsIngress(dispatch, lambda: _read_settings_lane(settings_lane, ingress),
                              lambda: quits.append(tuple(selected)))
    frames = [(True, "MODEL\tnew\tcostume")] + ([(True, "LAUNCH")] if launch else [])
    p = _settings_child(settings_lane, ingress, frames, wizard=True)
    p.finished.connect(lambda *_: ingress.finished(p), Qt.ConnectionType.QueuedConnection)
    p.start()
    assert p.waitForFinished(3000) and p.exitCode() == 0 and not bytes(p.readAllStandardError())
    if nested:
        ingress.poll()
    else:
        app.processEvents()  # Finished arrives before the first scheduled IPC poll.
    assert ingress.process is None and selected == ["new", "costume"]
    assert (launches, quits) == (([tuple(selected)], []) if launch else ([], [tuple(selected)]))
