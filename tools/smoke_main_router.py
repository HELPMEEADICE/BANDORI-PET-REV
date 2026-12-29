"""Run on an interactive desktop after building the release binaries and extensions.

    python tools/smoke_main_router.py
    python tools/smoke_main_router.py --steady-seconds 300
    python tools/smoke_main_router.py --startup-only --project ../baseline

Two separate interpreters run the real main.main(), including tray, Qt loop,
process ownership, IPC and shutdown. Only the test driver polls assertions.
The source build stores user data beside main.py, so never import the working
tree's application in this process. Stage a fresh disposable copy instead.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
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


def scenario(controller, ui, ipc, owner, restart, steady_seconds, started_at=None):
    from bandori_core.ipc_bus import send_ipc_message
    from bandori_core.settings_bus import publish_settings

    def peers(kind):
        return {p for p, k, _, _ in ipc.router.peers() if k == kind}

    def ready(*models):
        ids = {ui.screen_instance(m["character"]) for m in models}
        return (None not in ids and ids == peers("PET") and len(ids) == len(models)
                and all(ui.roles[m["character"]]["mode"] == m["pet_mode"]
                        and ui._pet_info(m["character"])["position"] for m in models))

    if restart:
        yield "restart on persisted Live2D model", lambda: ready(LIVE)
        assert ui.cfg.get("fps") == 47
        return

    yield "single pixel pet", lambda: ready(PIXEL)
    if started_at is not None:
        elapsed = (time.monotonic_ns() - started_at) / 1_000_000
        print("startup", json.dumps({"pixel_ready_ms": elapsed}))
        return
    first = ui.screen_instance("arisa")
    assert publish_settings({"models": [PIXEL, LIVE], "fps": 47})
    yield "pixel and Live2D together", lambda: first not in peers("PET") and ready(PIXEL, LIVE)
    assert not ipc.position(first)
    live = ui.screen_instance("anon")
    before = ui._pet_info("anon")["position"]
    readiness = ui.roles["anon"]["position"]
    x, y = before["x"], before["y"]
    ui.control("anon", "position", instance=live, x=x + (80 if x < 160 else -80), y=y)
    yield "new native position snapshot", lambda: ui._pet_info("anon")["position"]["x"] != x
    assert ui.roles["anon"]["position"] is readiness
    assert ui.screen_instance("anon") == live

    statuses = {}
    original = ui.handle_event

    def observe(event):
        if event["event"] == "status":
            statuses[event["instance"]] = event["data"]
        original(event)

    ui.handle_event = observe
    assert send_ipc_message('ACTION\tanon\twink01\nEMOTION\t{"character":"anon","expression_tags":["smile"]}'
                            '\nPREVIEW_MOTION\tanon\tbye01\tsmile01\nLIP\tanon\t0.5\t0.25')
    ipc.router.sync()
    for char in ("arisa", "anon"):
        ui.control(char, "status")
    yield "targeted lip and settings", lambda: len(statuses) == 2
    ui.handle_event = original
    assert statuses[live]["mouth"] == [0.5, 0.25], statuses
    assert statuses[ui.screen_instance("arisa")]["mouth"] == [0, 0], statuses
    assert all(s["fps"] == 47 for s in statuses.values())
    assert send_ipc_message("LIP\tanon\t0\t0")

    if steady_seconds:
        import psutil

        ids = peers("PET")
        processes = [psutil.Process()] + [psutil.Process(int(p.rsplit("-", 1)[1])) for p in sorted(ids)]
        initial = ipc.router.stats()
        started = time.monotonic()
        elapsed = 0
        while elapsed < steady_seconds:
            elapsed = min(steady_seconds, elapsed + 10)
            yield f"two pets at {elapsed}s", lambda: time.monotonic() - started >= elapsed
            assert ids == peers("PET") and all(ipc.position(p) for p in ids)
            assert all(p.is_running() for p in processes)
            current = ipc.router.stats()
            delta = {k: current[k] - initial[k] for k in ("received", "events", "forwarded", "coalesced")}
            resources = [{"pid": p.pid, "threads": p.num_threads(), "rss": p.memory_info().rss,
                          "handles": p.num_handles() if os.name == "nt" else p.num_fds()} for p in processes]
            print("monitor", elapsed, json.dumps(dict(delta=delta, processes=resources)))
            assert not current["dropped_transient"]

    assert publish_settings(dict(models=[LIVE], character="anon", costume=LIVE["costume"]))
    yield "switch to Live2D", lambda: live not in peers("PET") and ready(LIVE)
    victim = ui.screen_instance("anon")
    process, = [p for p in owner._children if p.property("pet_instance") == victim]
    process.kill()
    yield "owned pet crash cleanup", lambda: not peers("PET") and "anon" not in ui.roles
    assert ipc.position(victim) is None
    controller.call("reload_pets")
    yield "new generation", lambda: ready(LIVE) and ui.screen_instance("anon") != victim

    ui.show_menu("anon", dict(x=300, y=300))
    yield "native radial", lambda: (ui.rust_radial.child and ui.rust_radial.child.ready
                                    and ui.rust_radial.child.sessions["anon"].opened)
    ui.rust_radial.dismiss("anon")
    controller.call("open_chat")
    yield "chat", lambda: peers("CHAT") and ui.rust_chat.chat.ready
    assert publish_settings(dict(compact_ai_window_enabled=True, ai_event_overlay_enabled=True,
                                 compact_ai_window_auto_hide=True, compact_ai_window_show_on_hover=False))
    yield "subscribe AI events", lambda: ui.cfg.get("compact_ai_window_enabled")
    assert send_ipc_message('AI_EVENT\t{"character":"anon","state":"thinking","text":"offline probe"}')
    yield "AI event and compact binding", lambda: (
        peers("COMPACT") and ui.rust_chat.compact.ready and ui._overlays["anon"].visible
        and ui._overlays["anon"].instance == ui.screen_instance("anon"))
    controller.call("open_settings")
    yield "settings process", lambda: peers("SETTINGS")


def exercise(restart, steady_seconds, started_at=None):
    folder = Path.cwd().resolve()
    if folder == ROOT or (folder / ".smoke").read_text("ascii") != os.environ["BANDORI_PET_IPC_SERVER_NAME"]:
        raise RuntimeError("Refusing to run outside the disposable installation")
    sys.path.insert(0, str(folder))
    sys.argv[:] = ["main.py", "--safe-mode"]
    import psutil
    from bandori_core import process_utils, startup_manager
    assert process_utils.app_data_dir() == folder
    # A source run normally repairs an installed Windows startup entry.
    startup_manager.repair_startup_command = lambda: False
    process_utils.ensure_windows_app_user_model_shortcut = lambda *args, **kwargs: True
    import main
    from bandori_core.ipc_bus import main_queue_paths
    from bandori_ui.native_pet_services import NativePetServices

    completed = False
    failed = []
    children = {}
    bind = main.MainRuntimeController.bind

    def drive(controller, **operations):
        bind(controller, **operations)
        app = main.QApplication.instance()
        owner = app.findChild(main.OwnedProcesses)
        ui = app.findChild(NativePetServices)
        ipc = app.findChild(main.MainIpc)
        steps = scenario(controller, ui, ipc, owner, restart, steady_seconds, started_at)
        timer = main.QTimer(app)
        check = None
        deadline = 0
        label = ""

        def tick():
            nonlocal completed, check, deadline, label
            try:
                for p in owner._children:
                    pid = p.processId()
                    if pid and pid not in children:
                        try:
                            children[pid] = psutil.Process(pid)
                        except psutil.NoSuchProcess:
                            # Replaced pets can exit before their finished signal.
                            continue
                if check and not check():
                    if time.monotonic() > deadline:
                        raise TimeoutError((label, ipc.router.peers(), ui.roles, ipc.router.stats()))
                    return
                if check:
                    print("OK", label)
                label, check = next(steps)
                deadline = time.monotonic() + 20
                return
            except StopIteration:
                completed = True
            except Exception:
                failed.append(traceback.format_exc())
            timer.stop()
            stats = ipc.router.stats()
            print("router", stats)
            controller.call("quit")
            if any(stats[k] for k in ("dropped_reliable", "event_overflow", "publish_errors", "read_errors")):
                failed.append(str(stats))

        timer.timeout.connect(tick)
        timer.start(10 if started_at is not None else 40)

    main.MainRuntimeController.bind = drive
    sys.excepthook = lambda *args: failed.extend(traceback.format_exception(*args))
    code = main.main()
    sys.excepthook = sys.__excepthook__
    if failed or not completed or code:
        raise RuntimeError(f"main exited with {code}, completed={completed}\n" + "".join(failed))
    assert not any(t.name == "IPC business events" for t in threading.enumerate())
    assert not any(p.exists() for p in main_queue_paths())
    assert not any(p.is_running() for p in children.values())
    print("OK clean shutdown,", len(children), "owned children reaped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steady-seconds", type=int, default=0, help="Observe a pair of active pets before switching")
    parser.add_argument("--project", type=Path, default=ROOT, help="Checkout containing built Python extensions")
    parser.add_argument("--startup-only", action="store_true", help="Measure child launch to first pixel position")
    parser.add_argument("--started-at", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--case", choices=("startup", "restart"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.steady_seconds < 0:
        parser.error("steady time must be nonnegative")
    if args.case:
        exercise(args.case == "restart", args.steady_seconds, args.started_at)
    else:
        with tempfile.TemporaryDirectory(prefix="bandori-smoke-") as tmp:
            environment = stage(Path(tmp), args.project.resolve(strict=True))
            cases = ("startup",) if args.startup_only else ("startup", "restart")
            for case in cases:
                start = ["--started-at", str(time.monotonic_ns())] if args.startup_only else []
                subprocess.run([sys.executable, "-I", "-u", "-X", "utf8", str(Path(__file__).resolve()),
                                "--case", case, "--steady-seconds", str(args.steady_seconds), *start],
                               cwd=tmp, env=environment, timeout=120 + args.steady_seconds, check=True)
