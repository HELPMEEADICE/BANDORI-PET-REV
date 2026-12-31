import json
import os
import sqlite3
from contextlib import closing
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from shiboken6 import isValid

from bandori_core import database_manager as db
from bandori_core.config_manager import ConfigManager
from bandori_core.data_package import BUILTIN_LLM_API_PROFILE_NAMES, DATA_PACKAGE_FORMAT
from bandori_core.i18n_manager import tr
from bandori_core.settings_bus import deliver_screen_reply
from tests.native_settings import active_settings, settings_runtime as settings_runtime
from settings_window.pages.data import DataManagementPageMixin
from tests.test_config_save_result import _block_config_replace
from settings_window.settings_window import SettingsWindow
from tests.test_settings_screen_awareness_layout import Card


class ImportPage(DataManagementPageMixin, Card):
    from settings_window.settings_window import SettingsWindow
    _llm_config_widgets_ready = SettingsWindow._llm_config_widgets_ready
    _asr_config_widgets_ready = SettingsWindow._asr_config_widgets_ready
    _tts_config_widgets_ready = SettingsWindow._tts_config_widgets_ready

    def _memory_page_ready(self):
        return False


@pytest.fixture
def transfer(tmp_path, monkeypatch, settings_runtime):
    app = QApplication.instance() or QApplication([])
    cfg_path, db_path = settings_runtime.path, tmp_path / 'history.db'
    owner = ConfigManager(cfg_path)
    real_import = partial(db.import_relationship_data, db_path=db_path)
    real_export = partial(db.export_relationship_data, db_path=db_path)
    imported = Mock(wraps=real_import)
    monkeypatch.setattr(db, 'import_relationship_data', imported)
    monkeypatch.setattr(db, 'export_relationship_data', real_export)
    page = ImportPage()
    page._cfg = ConfigManager(cfg_path)
    page._build_screen_awareness_section(page)
    from qfluentwidgets import InfoBar
    page.show()
    commands, replies, queries = [], settings_runtime.replies, []
    relay = settings_runtime
    page.settings_changed.connect(lambda data: commands.append(dict(data)))
    page._ipc_output = queries.append
    success = Mock(wraps=InfoBar.success)
    monkeypatch.setattr('settings_window.pages.data.InfoBar.success', success)

    def submit(sections):
        page._start_data_import(page._prepare_data_import(sections))

    def apply():
        assert commands[-1]["screen_settings_operation"].startswith("import:")
        accepted = relay.submit(commands[-1])
        if accepted:
            owner.load()
        assert not any(json.loads(line.split("\t", 1)[1]).get("code") == "processing"
                       for line in replies if line.startswith("SCREEN_STATUS\t"))
        ack, = (line for line in replies if line.startswith('SCREEN_SETTINGS_ACK\t'))
        return ack

    yield SimpleNamespace(page=page, path=cfg_path, owner=owner, db_path=db_path, rows=real_export,
                          imported=imported, submit=submit, apply=apply, relay=relay, queries=queries,
                          commands=commands, replies=replies, success=success)
    for bar in page.findChildren(InfoBar):
        bar.close()
    page.close()
    page.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def relationship(text='first'):
    return {'relationship': {'relationship_states': [{'character': 'kasumi', 'affection': 76}],
                             'character_memories': [{'character': 'kasumi', 'content': text}]}}


def click_notice(page, key):
    button, = [b for b in page._data_import.notice.findChildren(QPushButton) if b.text() == tr(key)]
    button.click()


@pytest.mark.parametrize('screen', [False, True])
def test_rejected_replace_never_leaks_into_later_save(transfer, screen):
    t = transfer
    ordinary = {'tts': {'config': {'tts_language': 'a-test-language'}}}
    if screen:
        ordinary['screen_awareness'] = {'config': {'screen_awareness_enabled': True}}
    ordinary['relationship'] = relationship()
    old = t.path.read_bytes()
    t.submit(ordinary)
    with _block_config_replace(t.path):
        ack = t.apply()
    deliver_screen_reply(t.page, ack)
    assert t.path.read_bytes() == old and not t.relay.latest_settings_line
    assert not t.page._cfg.get('screen_awareness_enabled') and not t.page._screen_awareness_enabled.isChecked()
    for cfg in (t.page._cfg, t.owner):
        assert cfg.get('tts_language') != 'a-test-language'
        cfg.set('fps', 60)
        assert cfg.save()
    assert ConfigManager(t.path).get('tts_language') != 'a-test-language'
    assert not t.imported.called and not t.success.called
    click_notice(t.page, 'SettingsWindow.data_import_retry')
    deliver_screen_reply(t.page, t.apply())
    assert t.page._cfg.get('tts_language') == t.owner.get('tts_language') == 'a-test-language'
    assert t.page._screen_awareness_enabled.isChecked() == screen
    t.success.assert_called_once()
    t.imported.assert_called_once()


def test_native_rollback_and_retry_only_unfinished_relationship(transfer):
    t = transfer
    before = t.rows()  # Initializes the actual native schema at the explicit temporary path.
    with closing(sqlite3.connect(t.db_path)) as sql:
        sql.execute("CREATE TRIGGER refuse_memory BEFORE INSERT ON character_memories "
                    "BEGIN SELECT RAISE(ABORT, 'injected memory failure'); END")
    t.submit({'relationship': relationship(), 'screen_awareness': {'config': {'screen_awareness_enabled': True}},
              'llm': {'config': {'llm_model_id': 'one'}}, 'asr': {'config': {'asr_language': 'ja'}}})
    ack = t.apply()
    assert not t.imported.called
    deliver_screen_reply(t.page, ack)
    assert t.rows() == before and not t.success.called
    assert t.page._screen_awareness_enabled.isChecked() and t.page._cfg.get('asr_language') == 'ja'
    label = t.page._data_import.notice.contentLabel
    assert label.isVisible() and ''.join(tr('SettingsWindow.data_import_partial').split()) in ''.join(label.text().split())
    # Another editor commits after the partial import. Never replay or roll back that edit.
    assert t.owner.save(patch={'llm_model_id': 'two', 'screen_awareness_enabled': False})
    t.page.apply_remote_settings({'llm_model_id': 'two', 'screen_awareness_enabled': False})
    assert t.page._cfg.get('llm_model_id') == 'two'
    with closing(sqlite3.connect(t.db_path)) as sql:
        sql.execute('DROP TRIGGER refuse_memory')
    click_notice(t.page, 'SettingsWindow.data_import_retry')
    deliver_screen_reply(t.page, ack)
    rows = t.rows()
    assert [r['affection'] for r in rows['relationship_states']] == [76]
    assert [r['content'] for r in rows['character_memories']] == ['first']
    assert t.imported.call_count == 2 and len(t.commands) == 1
    assert ConfigManager(t.path).get('llm_model_id') == 'two' and not t.page._screen_awareness_enabled.isChecked()
    t.success.assert_called_once()


def test_unknown_then_late_ack_and_interleaved_new_import(transfer, monkeypatch):
    t = transfer
    monkeypatch.setattr('settings_window.pages.screen_awareness._RECEIPT_DELAYS_MS', (1,))
    t.submit({'relationship': relationship('old'), 'screen_awareness': {'config': {'screen_awareness_enabled': True}}})
    op = t.commands[0]['screen_settings_operation']
    old = t.apply()  # Disk committed, ACK was lost. A timeout is not a refusal.
    QTest.qWait(35)
    click_notice(t.page, 'SettingsWindow.data_import_query')
    assert t.queries == ['SCREEN_SETTINGS_QUERY\t' + op] and len(t.commands) == 1
    assert not t.page._screen_awareness_enabled.isChecked() and not t.imported.called and not t.success.called
    t.submit({'relationship': relationship('new'), 'screen_awareness': {'config': {'screen_awareness_enabled': False}}})
    assert len(t.commands) == 2 and not t.imported.called
    new = t.apply()
    deliver_screen_reply(t.page, new)
    deliver_screen_reply(t.page, old)
    deliver_screen_reply(t.page, new)
    assert not ConfigManager(t.path).get('screen_awareness_enabled') and not t.page._screen_awareness_enabled.isChecked()
    assert [r['content'] for r in t.rows()['character_memories']] == ['new']
    t.imported.assert_called_once()
    t.success.assert_called_once()


@pytest.mark.parametrize("missing", [False, True])
def test_committed_config_read_failure_retries_sync_not_write(transfer, missing):
    t = transfer
    t.submit({'relationship': relationship(), 'asr': {'config': {'asr_language': 'ja'}}})
    ack = t.apply()
    committed = t.path.read_bytes()
    if missing:
        t.path.unlink()
    else:
        t.path.write_bytes(b'[]')
    deliver_screen_reply(t.page, ack)
    assert not t.imported.called and not t.success.called
    assert not t.path.exists() if missing else t.path.read_bytes() == b'[]'
    assert t.page._data_import.notice.isVisible()
    t.path.write_bytes(committed)
    click_notice(t.page, 'SettingsWindow.data_import_retry')
    assert len(t.commands) == 1 and t.page._cfg.get('asr_language') == 'ja'
    t.imported.assert_called_once()
    t.success.assert_called_once()


def test_late_configuration_command_cannot_overwrite_new_import(transfer):
    t = transfer
    def package(model):
        return {'llm': {'config': {'llm_model_id': model}}, 'relationship': relationship(model)}
    t.submit(package('old'))
    t.submit(package('new'))
    deliver_screen_reply(t.page, t.apply())
    assert not t.relay.submit(t.commands[0])
    assert ConfigManager(t.path).get('llm_model_id') == t.page._cfg.get('llm_model_id') == 'new'
    assert [r['content'] for r in t.rows()['character_memories']] == ['new']
    t.success.assert_called_once()


def test_query_recovers_unknown_receipt_once(transfer, monkeypatch):
    t = transfer
    monkeypatch.setattr('settings_window.pages.screen_awareness._RECEIPT_DELAYS_MS', (1,))
    t.submit({'relationship': relationship(), 'asr': {'config': {'asr_language': 'ja'}}})
    ack = t.apply()
    QTest.qWait(35)
    click_notice(t.page, 'SettingsWindow.data_import_query')
    deliver_screen_reply(t.page, ack)
    deliver_screen_reply(t.page, ack)
    assert len(t.commands) == 1 and t.page._cfg.get('asr_language') == 'ja'
    t.imported.assert_called_once()
    t.success.assert_called_once()


def test_explicit_refusal_and_relation_only_import(transfer):
    t = transfer
    t.submit({'relationship': relationship('refused'), 'misc': {'config': {'fps': 42}}})
    op = t.commands[0]['screen_settings_operation']
    t.commands[0]["screen_awareness_test_requested"] = True  # Reject a malformed paid import.
    deliver_screen_reply(t.page, t.apply())
    label = t.page._data_import.notice.contentLabel
    assert label.isVisible() and ''.join(label.text().split()) == ''.join(tr('SettingsWindow.data_import_rejected').split())
    before = t.path.read_bytes()
    t.submit({'relationship': relationship('only')})
    t.page.accept_screen_receipt({'operation': op, 'accepted': True})
    assert t.path.read_bytes() == before and len(t.commands) == 1
    assert [r['content'] for r in t.rows()['character_memories']] == ['only']
    t.success.assert_called_once()


def test_profile_merge_excludes_package_secrets_and_never_publishes_local_keys(transfer):
    t = transfer
    existing = {'name': 'local', 'llm_api_key': 'kept-secret'}
    assert ConfigManager(t.path).save(patch={'llm_api_profiles': [existing, {'name': 'untouched'}],
                                            'llm_api_key': 'top-level-secret'})
    builtin = next(iter(BUILTIN_LLM_API_PROFILE_NAMES))
    t.submit({'llm': {'config': {'llm_model_id': 'destination', 'llm_api_key': 'forged', 'fps': 35,
                                 'llm_active_api_profile': builtin, 'llm_api_profiles': [
                                     {**existing, 'llm_api_key': 'forged', 'llm_model_id': 'changed'},
                                     {'name': builtin, 'llm_model_id': 'forged'}, {'name': 'new'}]}}})
    assert 'fps' not in t.commands[0] and 'forged' not in json.dumps(t.commands)
    deliver_screen_reply(t.page, t.apply())
    assert 'secret' not in t.relay.latest_settings_line and 'forged' not in t.relay.latest_settings_line
    cfg = ConfigManager(t.path)
    profiles = {p['name']: p for p in cfg.get('llm_api_profiles')}
    assert {'untouched', 'new', builtin} <= profiles.keys()
    assert profiles['local']['llm_api_key'] == 'kept-secret' and profiles['local']['llm_model_id'] == 'changed'
    assert t.page._cfg.get('llm_api_profiles') == cfg.get('llm_api_profiles')
    assert cfg.get('llm_api_key') == 'top-level-secret' and not cfg.get('llm_active_api_profile')


@pytest.mark.parametrize('document', [None, ['bad'], {'relationship': {'relationship': []}},
                                      {'tts': {'config': {}}}, {'misc': {'config': {'fps': 'bad'}}}])
def test_invalid_empty_or_cancelled_import_has_no_writes(transfer, tmp_path, monkeypatch, document):
    t = transfer
    path = tmp_path / 'package.json'
    body = {'format': DATA_PACKAGE_FORMAT, 'sections': document or {'relationship': relationship()}}
    path.write_text(json.dumps(body), encoding='utf-8')
    t.page._get_data_open_file_name = lambda *_: (str(path), '')
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, 'warning', confirm)
    before = t.path.read_bytes()
    t.page._import_data_package()
    assert confirm.called == (document is None)
    assert not t.commands and not t.imported.called and not t.success.called and t.path.read_bytes() == before


@pytest.fixture
def loaded_llm(transfer, monkeypatch):
    # Real lazy pages and teardown with the fixture role and no registry access.
    from bandori_models import model_manager

    monkeypatch.setattr(model_manager, "MODELS_DIR", transfer.path.parent / "models")
    catalog = model_manager.ModelManager()
    monkeypatch.setattr("settings_window.settings_window.is_startup_supported", lambda: False)
    page = SettingsWindow(catalog, config_manager=ConfigManager(transfer.path), show_launch=False)
    page._build_screen_awareness_section(page).hide()
    page.show()
    page._on_nav_selected("llm")
    assert page._llm_config_widgets_ready()
    yield page
    page.close()
    page.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    assert not isValid(page)


def test_export_keeps_unsaved_screen_and_both_destination_drafts(transfer, tmp_path, loaded_llm):
    t, page = transfer, loaded_llm
    keys = ('llm_api_url', 'llm_model_id', 'llm_aux_api_url', 'llm_aux_model_id', 'llm_api_key', 'llm_aux_api_key')
    saved = {k: 'saved-' + k for k in keys}
    assert page._cfg.save(patch=saved)
    page._screen_awareness_enabled.setChecked(True)
    for key in keys:
        getattr(page, '_' + key).setText('draft-' + key)
    page._llm_custom_system_prompt.setPlainText('ordinary change')
    target = tmp_path / 'export.json'
    page._get_data_save_file_name = lambda *_: (str(target), '')
    emitted = []
    page.settings_changed.connect(emitted.append)
    page._export_data_package()
    sections = json.loads(target.read_text(encoding='utf-8'))['sections']
    assert not sections['screen_awareness']['config']['screen_awareness_enabled']
    assert not ConfigManager(t.path).get('screen_awareness_enabled') and page._screen_awareness_enabled.isChecked()
    llm = sections['llm']['config']
    assert llm['llm_custom_system_prompt'] == 'ordinary change' and not emitted
    for key in keys:
        assert page._cfg.get(key) == ConfigManager(t.path).get(key) == saved[key]
        assert getattr(page, '_' + key).text() == 'draft-' + key
        if key.endswith('api_key'):
            assert key not in llm
        else:
            assert llm[key] == saved[key]


def test_profile_edit_between_import_preparation_and_native_write(transfer, monkeypatch):
    import subprocess
    import sys
    t = transfer
    assert t.owner.save(patch={"llm_api_profiles": [{"name": "same", "llm_api_key": "before"}]})
    t.submit({"llm": {"config": {"llm_api_profiles": [{"name": "same", "llm_model_id": "imported"}]}}})
    original = t.relay.submit
    def interleaved(data):
        result = subprocess.run([sys.executable, "-c",
            "from bandori_core.config_manager import ConfigManager; import sys; "
            "assert ConfigManager(sys.argv[1]).save(patch={'llm_api_profiles': "
            "[{'name':'same','llm_api_key':'concurrent-key'},{'name':'added'}]})", str(t.path)],
            capture_output=True, timeout=30)
        assert result.returncode == 0 and not result.stderr, result.stderr
        return original(data)
    monkeypatch.setattr(t.relay, "submit", interleaved)
    deliver_screen_reply(t.page, t.apply())
    profiles = {p["name"]: p for p in t.page._cfg.get("llm_api_profiles")}
    assert profiles["same"]["llm_api_key"] == "concurrent-key" and "added" in profiles
    assert profiles["same"]["llm_model_id"] == "imported"
    assert "concurrent-key" not in t.relay.latest_settings_line
    t.success.assert_called_once()


@pytest.mark.parametrize("llm_only", [False, True])
@pytest.mark.parametrize("old_import", [False, True])
def test_registration_replay_after_newer_pipe_ack_preserves_receiver_and_screen_draft(transfer, llm_only, old_import):
    t = transfer
    def package(model, enabled):
        sections = {"llm": {"config": {"llm_aux_model_id": model}}}
        if not llm_only:
            sections["screen_awareness"] = {"config": {"screen_awareness_enabled": enabled,
                                                       "screen_awareness_model_mode": "aux"}}
        return sections
    if old_import:
        t.submit(package("", False))
        deliver_screen_reply(t.page, t.apply())
    else:
        first = {k: v for section in package("", False).values() for k, v in section["config"].items()}
        assert t.relay.submit(first)
    old = t.relay.replay()
    if llm_only:
        t.page._set_screen_awareness_model_mode("aux")
        t.page._screen_awareness_include_window_title.setChecked(True)
    t.submit(package("valid", True))
    deliver_screen_reply(t.page, t.apply())
    if not llm_only:
        t.page._screen_awareness_include_window_title.setChecked(True)
    t.page.apply_remote_settings(json.loads(old.partition("\t")[2]))
    assert not t.page._screen_vision_warning.isVisible() and t.page._cfg.get("llm_aux_model_id") == "valid"
    assert t.page._screen_awareness_enabled.isChecked() != llm_only
    assert t.page._screen_awareness_include_window_title.isChecked()
    assert not t.page._cfg.get("screen_awareness_include_window_title")


@pytest.mark.parametrize("key,value", [
    ("llm_api_url", {}), ("llm_aux_model_id", []), ("llm_web_search_enabled", "false"),
    ("llm_enable_thinking", 1), ("llm_api_profiles", [{"name": "p", "llm_api_url": {}}]),
    ("llm_api_profiles", [{"name": ["p"]}]),
])
def test_loaded_llm_rejects_invalid_mixed_package_at_ui_and_owner(transfer, loaded_llm, tmp_path, key, value):
    import time
    t, page = transfer, loaded_llm
    assert page._llm_api_url.isVisible()
    page._llm_api_url.setText("pending")
    sections = {"llm": {"config": {key: value}}, "relationship": relationship()}
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps({"format": DATA_PACKAGE_FORMAT, "sections": sections}), encoding="utf-8")
    page._get_data_open_file_name = lambda *_: (str(path), "")
    before = t.path.read_bytes()
    commands = []
    page.settings_changed.connect(commands.append)
    page._import_data_package()
    assert not commands and page._llm_api_url.text() == "pending"
    assert not t.relay.submit({key: value, "screen_settings_operation": f"import:{time.perf_counter_ns()}:bad"})
    assert t.path.read_bytes() == before and not t.imported.called and not t.success.called


def test_first_run_export_uses_defaults_not_unsaved_receiver(transfer, loaded_llm, tmp_path):
    page = loaded_llm
    page._cfg = ConfigManager(tmp_path / "first-run.json")
    page._llm_model_id.setText("draft")
    target = tmp_path / "export.json"
    page._get_data_save_file_name = lambda *_: (str(target), "")
    page._export_data_package()
    llm = json.loads(target.read_text(encoding="utf-8"))["sections"]["llm"]["config"]
    assert llm["llm_model_id"] == "" and page._llm_model_id.text() == "draft"


def test_failed_export_has_one_owned_error_and_interactive_save_reports_failure(transfer, loaded_llm, monkeypatch):
    from qfluentwidgets import InfoBar
    page = loaded_llm
    error = Mock(wraps=InfoBar.error)
    monkeypatch.setattr(InfoBar, "error", error)
    before = transfer.path.read_bytes()
    with _block_config_replace(transfer.path):
        page._export_data_package()
        error.assert_called_once()
        bar, = page.findChildren(InfoBar)
        assert bar.isVisible() and error.call_args.args[0] == tr("SettingsWindow.data_export_failed_title")
        assert not page._save_llm_config()
        assert error.call_count == 2
        assert error.call_args.args[0] == tr("SettingsWindow.llm_save_failed_title", default="保存失败")
    assert transfer.path.read_bytes() == before and not transfer.success.called


@pytest.mark.parametrize("token,section,field", [
    ("1e309", "misc", "chat_display_names"),
    ("NaN", "misc", "chat_display_names"),
    ("Infinity", "llm", "llm_api_profiles"),
    ("-Infinity", "misc", "pinned_chat_keys"),
])
def test_nonfinite_json_refused_before_config_or_relationship_write(transfer, tmp_path, monkeypatch, token, section, field):
    _assert_refused_json_number(transfer, tmp_path, monkeypatch, token, section, field)


@pytest.mark.parametrize("number,field", [
    (10**400, "chat_display_names"), (-(10**400), "chat_display_names"),
    (2**64, "chat_display_names"), (-(2**63) - 1, "chat_display_names"),
    (2**64, "opacity"), (-(2**63) - 1, "fps"),
])
def test_unrepresentable_integer_refused_by_ui_and_owner(transfer, tmp_path, monkeypatch, number, field):
    _assert_refused_json_number(transfer, tmp_path, monkeypatch, str(number), "misc", field)


def _assert_refused_json_number(transfer, tmp_path, monkeypatch, token, section, field):
    import time
    t = transfer
    nested = {"extra": [{"n": "TOKEN"}]}
    value = [{"name": "local", **nested}] if section == "llm" else [nested] if field == "pinned_chat_keys" else nested
    if field in ("fps", "opacity"):
        value = "TOKEN"
    sections = {"misc": {"config": {"show_fps": True}}, "relationship": relationship()}
    sections.setdefault(section, {"config": {}})["config"][field] = value
    path = tmp_path / "numbers.json"
    path.write_text(json.dumps({"format": DATA_PACKAGE_FORMAT, "sections": sections}).replace('"TOKEN"', token),
                    encoding="utf-8")
    t.page._get_data_open_file_name = lambda *_: (str(path), "")
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", confirm)
    before = t.path.read_bytes()
    t.page._import_data_package()
    confirm.assert_not_called()
    direct = json.loads(path.read_text(encoding="utf-8"))["sections"][section]["config"]
    assert not t.relay.submit({**direct, "show_fps": True, "screen_settings_operation": f"import:{time.perf_counter_ns()}:raw"})
    assert not t.commands and not t.imported.called and not t.success.called and t.path.read_bytes() == before
    assert not t.db_path.exists() and not t.relay.latest_settings_line


def test_valid_nested_values_survive_import_after_filtering(transfer, loaded_llm):
    t, page = transfer, loaded_llm
    value = {"nested": [-(2**63), 2**63, 2**64 - 1, {"n": -1.25}]}
    sections = {"misc": {"config": {"show_fps": True, "chat_display_names": value, "unknown": float("nan")}},
                "llm": {"config": {"llm_api_profiles": [{"name": "test", "llm_api_key": float("inf")}]}},
                "relationship": relationship()}
    memory, = sections["relationship"]["relationship"]["character_memories"]
    memory.update(source_message_id=2**63 - 1, source_group_message_id=-(2**63))
    outbound = []
    page.connect_ipc_output(outbound.append)
    page._start_data_import(page._prepare_data_import(sections))
    line, = outbound
    command, payload = line.split("\t", 1)
    assert command == "SETTINGS"
    t.commands.append(json.loads(payload))
    deliver_screen_reply(page, t.apply())
    assert ConfigManager(t.path).get("chat_display_names") == value and page._cfg.get("show_fps")
    t.success.assert_called_once()
    t.imported.assert_called_once()
    saved_memory, = t.rows()["character_memories"]
    assert (saved_memory["source_message_id"], saved_memory["source_group_message_id"]) == (2**63 - 1, -(2**63))


@pytest.mark.parametrize("number", [2**63, -(2**63) - 1, 10**400, -(10**400)])
def test_relationship_integer_rejected_before_owner_submit_or_native_open(transfer, tmp_path, number):
    t = transfer
    data = relationship()
    data["relationship"]["character_memories"][0]["nested"] = [{"n": number}]
    before = t.path.read_bytes()
    with pytest.raises(ValueError, match="relationship"):
        t.submit({"misc": {"config": {"show_fps": True}}, "relationship": data})
    assert not t.commands and not t.imported.called and not t.success.called and t.path.read_bytes() == before
    with pytest.raises(ValueError, match="relationship"):
        t.imported(data["relationship"])
    assert not t.db_path.exists()


def test_nonfinite_relationship_rejected_before_config_submission(transfer):
    t = transfer
    data = relationship()
    data["relationship"]["relationship_states"][0]["affection"] = float("nan")
    with pytest.raises(ValueError):
        t.submit({"misc": {"config": {"show_fps": True}}, "relationship": data})
    assert not t.commands and not t.imported.called and not t.db_path.exists()


def test_observed_first_owner_save_prevents_missing_file_export(transfer, loaded_llm, tmp_path):
    page = loaded_llm
    with active_settings(tmp_path / "first-open", first_run=True) as ready:
        path = ready.path
        page._cfg = ConfigManager(path)
        commands = []
        page.settings_changed.connect(commands.append)
        page._start_data_import(page._prepare_data_import({"llm": {"config": {"llm_model_id": "first"}}}))
        assert not path.exists()
        assert ready.submit(commands[-1])
        ack, = (line for line in ready.replies if line.startswith("SCREEN_SETTINGS_ACK\t"))
        deliver_screen_reply(page, ack)
        assert page._cfg.get("llm_model_id") == "first"
        committed = path.read_bytes()
    path.unlink()
    page._llm_model_id.setText("unsaved")
    target = tmp_path / "export.json"
    dialog = Mock(return_value=(str(target), ""))
    page._get_data_save_file_name = dialog
    page._export_data_package()
    dialog.assert_not_called()
    assert not target.exists() and not path.exists() and page._llm_model_id.text() == "unsaved"
    path.write_bytes(committed)
    page._export_data_package()
    assert json.loads(target.read_text(encoding="utf-8"))["sections"]["llm"]["config"]["llm_model_id"] == "first"


def test_saved_observation_preserves_live_values_and_dirty_base(tmp_path):
    path = tmp_path / "first.json"
    local, owner = ConfigManager(path), ConfigManager(path)
    local.set("fps", 57)
    assert owner.save(patch={"fps": 48, "show_fps": True})
    assert local.saved_values(("fps", "show_fps")) == {"fps": 48, "show_fps": True}
    assert local.get("fps") == 57 and not local.get("show_fps")
    assert local.save()
    assert ConfigManager(path).saved_values(("fps", "show_fps")) == {"fps": 57, "show_fps": True}


def test_nonempty_model_save_failure_stops_export_before_loaded_llm(transfer, loaded_llm, tmp_path, monkeypatch):
    from qfluentwidgets import InfoBar
    page = loaded_llm
    model = transfer.path.parent / "models" / "anon" / "casual" / "example.model3.json"
    assert model.exists()
    assert page._cfg.save(patch={"models": [{"character": "anon", "costume": "casual"}]})
    page._configured_models = page._load_configured_models()
    assert model.samefile(page._configured_models[0]["path"])
    page._llm_custom_system_prompt.setPlainText("must not be synchronized")
    dialog = Mock(return_value=(str(tmp_path / "out.json"), ""))
    page._get_data_save_file_name = dialog
    old_prompt = page._cfg.get("llm_custom_system_prompt")
    before = transfer.path.read_bytes()
    error = Mock(wraps=InfoBar.error)
    monkeypatch.setattr(InfoBar, "error", error)
    with _block_config_replace(transfer.path):
        page._export_data_package()
        bar, = page.findChildren(InfoBar)
        assert bar.isVisible() and error.call_count == 1
        assert error.call_args.args[0] == tr("SettingsWindow.data_export_failed_title")
        assert page._cfg.get("llm_custom_system_prompt") == old_prompt
        dialog.assert_not_called()
        assert not page._save_configured_models()
        assert error.call_count == 2 and error.call_args.args[0] == tr("SettingsWindow.models_save_failed_title", default="保存失败")
    assert transfer.path.read_bytes() == before and not transfer.success.called
    # loaded_llm deletes the real parent and drains deferred Qt events.


@pytest.mark.parametrize("locale,label", [("zh_CN", "屏幕感知"), ("en_US", "Screen Awareness")])
def test_full_migration_processing_label_is_localized_on_page(loaded_llm, locale, label):
    from bandori_core.i18n_manager import current_language, set_language
    page = loaded_llm
    original = current_language()
    try:
        set_language(locale)
        page._on_nav_selected("data_management")
        combo = page._data_category_combo
        combo.setCurrentIndex(combo.findData("all"))
        QApplication.processEvents()
        hint = page._data_section_hint
        assert hint.isVisible() and f" / {label} / " in hint.text()
        assert "screen_awareness" not in hint.text() and combo.findData("screen_awareness") == -1
    finally:
        set_language(original)


def test_large_import_stdout_split_utf8_commits_once_and_notifies_running_consumers(settings_runtime):
    import time
    from bandori_core.ipc_bus import MAIN_IPC_SLOT_SIZE
    session = settings_runtime
    h, ui = session.host, session.pid
    prompt = "测试" * (MAIN_IPC_SLOT_SIZE // 6 + 1)
    op = f"import:{time.perf_counter_ns()}:large"
    command = {"screen_settings_operation": op, "llm_custom_system_prompt": prompt,
               "compact_ai_window_auto_hide_seconds": 700, "show_fps": True}
    raw = json.dumps({"version": 1, "id": 9999, "method": "settings.command", "params": {
        "command": "SETTINGS", "body": json.dumps(command, ensure_ascii=False)}}, ensure_ascii=False)
    assert len(raw.encode("utf-8")) > MAIN_IPC_SLOT_SIZE
    before = h.status()["revision"]
    h.write(ui, dict(op="split_utf8", line="RUNTIME\t" + raw))
    ack = h.wait_line(ui, "stdin", "SCREEN_SETTINGS_ACK\t")
    assert json.loads(ack.partition("\t")[2])["accepted"]
    update = h.wait_line(session.observer, "control", "SETTINGS\t")
    assert session.submit(command)
    assert h.status()["revision"] == before + 1
    assert h.recorded(session.observer, "control", "SETTINGS\t") == [update]
    saved = ConfigManager(session.path)
    assert saved.get("llm_custom_system_prompt") == prompt and saved.get("show_fps") is True
    assert saved.get("compact_ai_window_auto_hide_seconds") == 600
    command_name, keys = update.split("\t", 1)
    assert command_name == "SETTINGS"
    keys = json.loads(keys)
    assert sorted(keys) == ["compact_ai_window_auto_hide_seconds", "llm_custom_system_prompt", "show_fps"]
    assert saved.saved_values(keys) == {
        "llm_custom_system_prompt": prompt,
        "show_fps": True,
        "compact_ai_window_auto_hide_seconds": 600,
    }


@pytest.mark.parametrize("allow", [False, True])
def test_import_requires_explicit_receiver_consent(transfer, tmp_path, monkeypatch, allow):
    t = transfer
    assert t.owner.save(patch={"llm_api_key": "private-key"})
    path = tmp_path / "receivers.json"
    sections = {"llm": {"config": {
        "llm_api_url": "https://primary.example/v1",
        "llm_aux_api_url": "https://aux.example/v1",
        "llm_api_profiles": [{"name": "local", "llm_api_url": "https://profile.example/<img>"}],
    }}}
    path.write_text(json.dumps({"format": DATA_PACKAGE_FORMAT, "sections": sections}), encoding="utf-8")
    t.page._get_data_open_file_name = lambda *_: (str(path), "")
    yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
    confirm = Mock(side_effect=[yes, yes if allow else no])
    monkeypatch.setattr(QMessageBox, "warning", confirm)
    before = t.path.read_bytes()
    t.page._import_data_package()
    text = confirm.call_args.args[2]
    assert confirm.call_count == 2 and confirm.call_args.args[-1] == no
    assert "primary.example" in text and "aux.example" in text and "profile.example" in text
    assert "<img>" not in text and "private-key" not in text
    assert bool(t.commands) == allow and t.path.read_bytes() == before

def test_managed_import_retires_stale_reload_before_database_write(transfer, monkeypatch):
    import threading
    import time
    from settings_window.transactions import ConfigWriter

    t = transfer
    writer = t.page._config_writer = ConfigWriter(t.page, t.page._cfg, None)
    started, release = threading.Event(), threading.Event()
    reads, writes = [], []
    saved_values = ConfigManager.saved_values
    import_data = db.import_relationship_data

    def blocked_read(*args, **kwargs):
        reads.append(threading.current_thread())
        started.set()
        assert release.wait(5)
        return saved_values(*args, **kwargs)

    def observed_write(*args, **kwargs):
        writes.append(threading.current_thread())
        return import_data(*args, **kwargs)

    monkeypatch.setattr(ConfigManager, "saved_values", blocked_read)
    monkeypatch.setattr(db, "import_relationship_data", observed_write)
    try:
        for value in ("old", "new"):
            t.submit({"relationship": relationship(value), "llm": {"config": {"llm_model_id": value}}})
            deliver_screen_reply(t.page, t.apply())
            assert started.wait(2)
            assert not t.success.called and not writes
        release.set()
        deadline = time.monotonic() + 5
        while not t.success.called:
            assert time.monotonic() < deadline
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert len(reads) == 2 and len(writes) == 1
        assert all(thread is not threading.current_thread() for thread in reads + writes)
        assert t.page._cfg.get("llm_model_id") == "new"
        assert [row["content"] for row in t.rows()["character_memories"]] == ["new"]
        t.success.assert_called_once()
    finally:
        release.set()
        writer.close()
