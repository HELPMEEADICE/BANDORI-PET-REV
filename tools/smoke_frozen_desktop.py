"""Exercise the frozen Windows desktop and audit the owner's entire process tree.

Run this manually on an interactive machine against a freshly built directory.
Only this external observer uses psutil. The installed application receives
a system-only PATH, empty data and plugin directories, and private IPC.
"""
import argparse
from collections import Counter
import itertools
import json
from pathlib import Path
import sys
import tempfile
import time

import psutil

if __package__:
    from .smoke_frozen_runtime import component, environment
else:
    from smoke_frozen_runtime import component, environment


def pixel_fixture(data):
    # Catalog entries are only for selection. Pixel mode renders the shipped
    # sprite atlases. These empty marker files do not exercise a Live2D model.
    models = []
    for index, character in enumerate(("arisa", "rana")):
        model = data / "models" / character / "isolated"
        model.mkdir(parents=True)
        for name in ("probe.moc3", "probe.png"):
            (model / name).touch()
        manifest = {"FileReferences": {"Moc": "probe.moc3", "Textures": ["probe.png"]}}
        (model / "probe.model3.json").write_text(json.dumps(manifest), encoding="utf-8")
        models.append(dict(character=character, costume="isolated", pet_mode="pixel",
                           pixel_window_x=90 + 200 * index, pixel_window_y=120))
    config = dict(character="arisa", costume="isolated", models=models, pet_mode="pixel",
                  compact_ai_window_enabled=False, music_bounce_enabled=False,
                  proactive_companion_enabled=False)
    (data / "config.json").write_text(json.dumps(config), encoding="utf-8")


def audit(owner, state, expected):
    processes = [owner, *owner.children(recursive=True)]
    if state is not None:
        recorded = {owner.pid, *[c["pid"] for c in state["children"]]}
        if recorded != {p.pid for p in processes}:
            raise RuntimeError("Installed process tree differs from the runtime registry")
    names = Counter(p.name() for p in processes)
    if names != Counter(expected):
        raise RuntimeError(f"Unexpected process tree {names}")
    for proc in processes:
        modules = {Path(mapping.path).name.lower() for mapping in proc.memory_maps()}
        forbidden = ("python", "libpython", "qt6", "libqt6", "pyside6", "shiboken")
        if not modules or any(name.startswith(forbidden) for name in modules):
            raise RuntimeError(f"Cannot verify Python/Qt-free execution for {proc.name()}")
        print(f"OK native {proc.name()} PID {proc.pid}, {len(modules)} mapped files", flush=True)
    return processes


def exercise(root, data):
    env = environment(root, data)
    env.pop("BANDORI_PLUGIN_SAFE_MODE")
    pixel_fixture(data)
    counter = itertools.count(1)
    with component(root / "BandoriPet.exe", data, env, "--stdio", "--no-tray") as (child, receive, send):
        owner = psutil.Process(child.pid)

        def call(method, **params):
            key = next(counter)
            send(dict(version=1, id=key, method=method, params=params))
            reply = json.loads(receive())
            if reply.get("id") != key or "result" not in reply:
                raise RuntimeError(f"Invalid {method} reply: {reply.get('error', {}).get('code')}")
            return reply["result"]

        def until(predicate, label):
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                state = call("runtime.status")
                if state["pid"] != owner.pid or state["wizard"]:
                    raise RuntimeError("Owner did not find its isolated Pixel configuration")
                if predicate(state):
                    return state
                time.sleep(0.08)
            raise TimeoutError(f"Timed out waiting for {label}")

        def ready(state, kind):
            return any(c["kind"] == kind and c["ready"] and not c["retired"] for c in state["children"])

        pets = until(lambda s: len(s["pets"]) == 2 and all(
            p["mode"] == "pixel" and p["visible"] and p["position"] for p in s["pets"]
        ), "two visible Pixel pets")
        names = ["BandoriPet.exe", "bandori-pet-native.exe", "bandori-pet-native.exe"]
        native = audit(owner, pets, names)
        call("chat.open", character="arisa")
        until(lambda s: ready(s, "chat"), "chat")
        call("radial.open", character="rana", x=350, y=260)
        state = until(lambda s: ready(s, "radial") and ready(s, "chat"), "radial menu")
        native += audit(owner, state, [*names, "chat_process.exe", "bandori-radial.exe"])
        for _ in range(2):
            call("settings.open")
            state = until(lambda s: ready(s, "settings"), "settings")
            settings = psutil.Process(next(c["pid"] for c in state["children"] if c["kind"] == "settings"))
            modules = {Path(m.path).name.lower() for m in settings.memory_maps()}
            if not any(name.startswith("python3") for name in modules) or "qt6core.dll" not in modules:
                raise RuntimeError("Settings process did not load its bundled Python and Qt libraries")
            call("settings.close")
            state = until(lambda s: all(c["kind"] != "settings" for c in s["children"]), "settings exit")
            if settings.is_running():
                raise RuntimeError("Retired settings process still running")
            print(f"OK on-demand Python+Qt process {settings.pid} exited", flush=True)
        if any(not proc.is_running() for proc in native[:3]):
            raise RuntimeError("Opening and closing settings replaced a running pet")
        names.append("chat_process.exe")
        if ready(state, "radial"):
            names.append("bandori-radial.exe")
        native += audit(owner, state, names)
        call("runtime.shutdown")
    if any(p.is_running() for p in native):
        raise RuntimeError("Native process still running after owner shutdown")
    print("OK installed application released all children", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    root = args.directory.resolve(strict=True)
    if sys.platform != "win32":
        parser.error("This desktop audit checks Windows image names and DLLs")
    if (root / "config.json").exists() or (root / "data.db").exists() or any((root / "models").iterdir()):
        parser.error("Use an isolated, unconfigured release tree")
    with tempfile.TemporaryDirectory(prefix="Bandori 桌面 probe ") as tmp:
        exercise(root, Path(tmp))


if __name__ == "__main__":
    main()
