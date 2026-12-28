"""Launch a clean frozen desktop and have a managed guest confirm its startup event."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plugin_system import PluginInstaller, plugin_paths

NATIVE = """
from PySide6.QtCore import QTimer
from bandori_core import _pet_plugin

def activate_native(host):
    host.api.storage.set("backend", _pet_plugin.BACKEND)
    QTimer.singleShot(1250, host.application.quit)
"""
MANAGED = """
def activate(ctx):
    def started(payload):
        ctx.storage.set("started", True)
    ctx.events.on("app.started", started)
"""


def smoke(directory: Path) -> None:
    if os.name == "nt":
        from bandori_core.startup_manager import current_startup_command
        if current_startup_command():
            raise RuntimeError("Use an isolated test account with Windows auto-start disabled")
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        # Windows and Linux portable builds write config.json beside the launcher.
        # Never start the artifact in place or copy an existing profile into the test.
        if any((directory / name).exists() for name in ("config.json", "data.db")):
            raise ValueError("Expected a clean cx_Freeze build")
        directory = shutil.copytree(directory, home / "frozen")
        executable = directory / ("BandoriPet.exe" if os.name == "nt" else "BandoriPet")
        data = home / "app"
        data.mkdir()
        paths = plugin_paths(home / "plugins")
        installer = PluginInstaller(paths)
        for mode, code, target in (("native", NATIVE, "main"), ("managed", MANAGED, "worker")):
            folder = home / mode
            folder.mkdir()
            (folder / "plugin.json").write_text(json.dumps({
                "schema_version": 1, "id": f"smoke.{mode}", "name": mode, "version": "1.0",
                "api": ">=1", "app": ">=1", "execution": mode, "language": "python",
                "entrypoints": {target: "main.py"}, "permissions": {"events": {"observe": ["app.started"]}},
            }), encoding="utf-8")
            (folder / "main.py").write_text(code, encoding="utf-8")
            installer.commit(installer.stage_local(folder), enable=True)
        env = dict(os.environ, BANDORI_PET_DATA_DIR=str(data), BANDORI_PET_PLUGIN_HOME=str(paths.root),
                   BANDORI_PET_IPC_SERVER_NAME="smoke-" + uuid4().hex, BANDORI_PLUGIN_SAFE_MODE="0",
                   QT_QPA_PLATFORM="offscreen", APPDATA=temp, LOCALAPPDATA=temp, HOME=temp,
                   XDG_DATA_HOME=temp, XDG_CONFIG_HOME=temp)
        with subprocess.Popen([str(executable)], cwd=directory, env=env,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as proc:
            try:
                assert proc.wait(timeout=25) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
        for mode, expected in (("native", {"backend": "rust-pet-plugin"}), ("managed", {"started": True})):
            storage = paths.data / f"smoke.{mode}" / "storage.json"
            assert storage.is_file(), (mode, [p.name for p in paths.logs.iterdir()])
            assert json.loads(storage.read_bytes()) == expected
        workers = {"plugin_worker", "bandori-wasm-worker"}
        for process in psutil.process_iter(["exe"]):
            path = Path(process.info["exe"] or "")
            assert path.stem not in workers or path.parent != directory
        print("Frozen host, native extension, managed startup callback, storage and exit passed")


if __name__ == "__main__":
    smoke(Path(sys.argv[1]).resolve())
