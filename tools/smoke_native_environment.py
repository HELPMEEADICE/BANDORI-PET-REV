"""Create a disposable native test installation from explicitly selected assets."""
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
PIXEL = dict(character="arisa", costume="casual", pet_mode="pixel")
LIVE = dict(character="anon", costume="casual-2023", pet_mode="live2d")


def stage(folder, project=ROOT):
    pet = project / "native/pet_backend/target/release"
    chat = project / "native/chat/target/release"
    suffix = ".exe" if sys.platform == "win32" else ""
    assets = {"win32": "pet_assets.dll", "darwin": "libpet_assets.dylib"}.get(sys.platform, "libpet_assets.so")
    binaries = {
        "BANDORI_PET_ASSETS": pet / assets,
        "BANDORI_PET_NATIVE": pet / ("bandori-pet-native" + suffix),
        "BANDORI_RUST_CHAT_EXE": chat / ("bandori-chat" + suffix),
        "BANDORI_RUST_RADIAL_EXE": chat / ("bandori-radial" + suffix),
    }
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BANDORI_", "PYTHON"))}
    for key, default in binaries.items():
        env[key] = str(Path(os.environ.get(key) or default).resolve(strict=True))
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "TEMP", "TMP", "TMPDIR", "BANDORI_PET_PLUGIN_HOME"):
        env[key] = str(folder / "home")
    (folder / "home").mkdir()
    env.update(BANDORI_PET_IPC_SERVER_NAME="probe-" + uuid.uuid4().hex, BANDORI_PLUGIN_SAFE_MODE="1",
               PYTHONNOUSERSITE="1", PYTHONUTF8="1", NO_PROXY="localhost,127.0.0.1,::1",
               HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
    packages = [p for p in project.glob("bandori_*") if p.is_dir()]
    packages.extend(project / p for p in ("plugin_system", "settings_window", "wayland"))
    for package in packages:
        for src in package.rglob("*"):
            if src.suffix in (".py", ".pyd", ".so") and src.is_file():
                dest = folder / src.relative_to(project)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
    for name in ("main.py", "settings_process.py", "plugin_worker.py", "logo.ico", "chat.ico",
                 "outfit.json", "band.json", "revue_starlight_band.json", "revue_starlight_outfit.json",
                 "models/arisa.zst", "models/anon.zst", "pixels/arisa.webp", "pixels/frames.json",
                 "events/birthday_db.json", "events/festival_db.json"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        # Worktrees can share the same untracked test models and pixel assets.
        source = ROOT if name.startswith(("models/", "pixels/")) else project
        shutil.copyfile(source / name, folder / name)
    shutil.copytree(project / "lang", folder / "lang")
    config = dict(
        **PIXEL, models=[PIXEL], language="zh", fps=45, live2d_scale=40, drag_locked=True,
        companion_enabled=False, napcat_enabled=False, ai_status_port_enabled=False,
        chat_integration_enabled=False, screen_awareness_enabled=False, music_bounce_enabled=False,
        birthday_tray_notifications_enabled=False, compact_ai_window_enabled=False,
        llm_live2d_outfit_recognition_enabled=False, tts_enabled=False,
        wayland_hyprland_global_pointer_allowed=False,
    )
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (folder / ".smoke").write_text(env["BANDORI_PET_IPC_SERVER_NAME"], encoding="ascii")
    return env
