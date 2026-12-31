"""Drive actual Qt widgets in a disposable copy owned by the Rust application.

The probe lives only in the staged settings entry. Neither release entry
recognises test commands. All API calls and commits use the real transport.
"""
import argparse
import json
from pathlib import Path
import tempfile

from smoke_native_host import Host, LIVE, active, prepare, ready


QT_DRIVER = '''
from pathlib import Path
import json
import sys
import traceback
import settings_impl
from PySide6.QtCore import QTimer

def record(label, **values):
    with Path(".probe").open("a", encoding="utf-8") as stream:
        print(json.dumps(dict(label=label, **values), ensure_ascii=False), file=stream)


class Probe(settings_impl.SettingsWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        QTimer.singleShot(700, self, self.drive)

    def accept_screen_receipt(self, receipt):
        if receipt.get("operation") == getattr(self, "_pending_apply_op", None):
            record("receipt", accepted=receipt.get("accepted"), reason=receipt.get("reason"))
        return super().accept_screen_receipt(receipt)

    def drive(self):
        try:
            assert self.isVisible()
            assert self._runtime_client is not None
            if self._first_run_wizard:
                # Existing local models advance to the selection page automatically.
                assert self._wizard_step == 1
                self._wizard_previous_step()
                assert self._wizard_step == 0
                self._wizard_next_step()
                assert self._wizard_step == 1
                self._on_char_selected("anon")
                button = next(b for b in self._costume_buttons if b.costume_id == "casual-2023")
                button.click()
                assert self._selected_model_item()["character"] == "anon"
                self._wizard_next_step()
                assert self._wizard_step == 2
                record("wizard")
                self._wizard_next_step()
            else:
                if hasattr(self, "_fps_slider"):
                    self._fps_slider.setValue(52)
                else:
                    self._fps = 52
                assert self._current_fps_setting() == 52
                record("apply")
                self._on_apply()
        except Exception:
            traceback.print_exc(file=sys.stderr)
            record("failed")
            self.close()

settings_impl.SettingsWindow = Probe
sys.exit(settings_impl.main())
'''


def check(folder):
    trace = folder / ".probe"
    if not trace.exists():
        return []
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert not any(e["label"] == "failed" or e.get("accepted") is False for e in events), events
    return events


def exercise(host, folder):
    host.wait("first run", lambda s: s["wizard"] and active(s, "settings") and not s["pets"])
    started = host.wait("wizard committed", lambda s: bool(check(folder)) and ready(s, LIVE) and not s["wizard"])
    host.native()
    first = check(folder)
    assert [e["label"] for e in first] == ["wizard", "receipt"], first
    assert first[1]["accepted"] is True
    host.call("settings.open")
    host.wait("settings reopened", lambda s: active(s, "settings"))
    applied = host.wait("settings applied", lambda s: check(folder) and not any(
        c["kind"] == "settings" for c in s["children"]) and ready(s, LIVE))
    assert started["pets"][0]["instance"] == applied["pets"][0]["instance"], "unnecessary restart"
    events = check(folder)
    assert [e["label"] for e in events[2:]] == ["apply", "receipt"], events
    assert events[-1]["accepted"] is True
    assert host.call("config.get", key="fps")["value"] == 52
    cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    assert cfg["fps"] == 52 and cfg["models"][0]["character"] == "anon"
    host.native()
    print("Verified three wizard steps, committed model, reopen and apply", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path, required=True)
    parser.add_argument("--extensions", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="Bandori 向导 QA ") as tmp:
        folder = Path(tmp)
        env = prepare(folder, args.extensions)
        env["RUST_LOG"] = "warn,BandoriPet=info"
        path = folder / "config.json"
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(models=[], character="", costume="", pet_mode="live2d", vsync=False)
        path.write_text(json.dumps(cfg), encoding="utf-8")
        entry = folder / "settings_process.py"
        entry.rename(folder / "settings_impl.py")
        entry.write_text(QT_DRIVER, encoding="utf-8")
        host = Host(args.program.resolve(strict=True), folder, env)
        try:
            exercise(host, folder)
        finally:
            host.close()


if __name__ == "__main__":
    main()
