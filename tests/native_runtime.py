"""Drive the installed Rust owner and real IPC queues with deterministic native peers."""
from contextlib import contextmanager
import itertools
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

import psutil


ROOT = Path(__file__).resolve().parents[1]
EXT = ".exe" if os.name == "nt" else ""
TARGET = Path(os.getenv("CARGO_TARGET_DIR", ROOT / "native/pet_backend/target")).resolve()


def executable(name):
    for profile in ("debug", "release"):
        path = TARGET / profile / (name + EXT)
        if path.is_file():
            return path
    raise FileNotFoundError(f"Build bandori-host and --example runtime_peer before testing ({name})")


def install(folder, *, roles=("anon",), config=None, missing=(), plans=(), dev=False):
    folder = Path(folder)
    fixture = folder / "fixture"
    fixture.mkdir(parents=True)
    for plan in plans:
        (fixture / plan).touch()
    if dev:
        (folder / "settings_process.py").touch()
    for entry in ("settings_process", "bandori-pet-native", "bandori-radial", "chat_process"):
        if dev and entry == "settings_process":
            continue
        if entry not in missing:
            src = executable("examples/runtime_peer")
            try:
                os.link(src, folder / (entry + EXT))
            except OSError:
                shutil.copy2(src, folder / (entry + EXT))
    for character in dict.fromkeys((*roles, "anon", "rana", "arisa")):
        for costume in ("live_default", "casual"):
            outfit = folder / "models" / character / costume
            outfit.mkdir(parents=True)
            (outfit / "example.moc3").touch()
            (outfit / "texture.png").touch()
            manifest = {"FileReferences": {"Moc": "example.moc3", "Textures": ["texture.png"]}}
            (outfit / "example.model3.json").write_text(json.dumps(manifest), encoding="utf-8")
    selection = [dict(character=c, costume="live_default") for c in roles]
    values = dict(models=selection, character=roles[0] if roles else "", costume="live_default" if roles else "",
                  compact_ai_window_enabled=False, music_bounce_enabled=False, proactive_companion_enabled=False)
    values.update(config or {})
    (folder / "config.json").write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    return folder


class Host:
    def __init__(self, root, options=(), *, plugin_home=None, session=None, ipc_directory=None,
                 tray=False, program=None, renderer_snapshot=False):
        self.root = root
        self.fixture = root / "fixture"
        self.cmd = [program or executable("BandoriPet"), "--root", root, "--data-dir", root,
                    "--stdio", "--safe-mode", *([] if tray else ["--no-tray"]), *options]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("BANDORI_", "OPENAI_", "ANTHROPIC_"))}
        if plugin_home is not None:
            assert Path(plugin_home).resolve() == root.resolve() / "plugins"
            self.cmd.remove("--safe-mode")
            self.env["BANDORI_PET_PLUGIN_HOME"] = str(plugin_home)
        if session is not None:
            self.env["BANDORI_PET_IPC_SERVER_NAME"] = session
        if renderer_snapshot:
            self.env["BANDORI_PET_SNAPSHOT"] = str(root / "renderer.png")
        self.env["BANDORI_PLUGIN_COMPONENT_TOKEN"] = "fixture-must-be-stripped"
        self.env["BANDORI_PLUGIN_RPC_TOKEN"] = "fixture-must-be-stripped"
        self.env["BANDORI_CHAT_SNDFILE_DLL"] = self.env["BANDORI_CHAT_PORTAUDIO_DLL"] = "untrusted.dll"
        self.env["RUST_LOG"] = "warn,BandoriPet=info"
        self.env.update(HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1")
        for key in ("USERPROFILE", "HOME", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
            self.env[key] = str(root)
        if ipc_directory is not None:
            for name in ("TEMP", "TMP", "TMPDIR"):
                self.env[name] = str(ipc_directory)
        self.proc = subprocess.Popen(self.cmd, cwd=root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        self.expected_exit = 0
        self.output = queue.Queue(maxsize=2048)
        self.errors = []
        self.events = []
        self.ids = itertools.count(1)
        self.seq = {}
        self.replies = {}
        self.children = {}
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.logger = threading.Thread(target=self._log, daemon=True)
        self.logger.start()

    def _log(self):
        for line in self.proc.stderr:
            self.errors.append(line.strip())

    def _read(self):
        try:
            for line in self.proc.stdout:
                self.output.put(json.loads(line))
        finally:
            self.output.put(None)

    def request(self, method, **params):
        key = next(self.ids)
        self.send(dict(version=1, id=key, method=method, params=params))
        return key

    def send(self, frame):
        self.proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def receive(self, key):
        deadline = time.monotonic() + 8
        while key not in self.replies:
            item = self.output.get(timeout=max(0.01, deadline-time.monotonic()))
            assert item is not None, (self.proc.poll(), self.errors[-5:])
            assert item["version"] == 1
            if "event" in item:
                self.events.append(item)
            else:
                self.replies[item["id"]] = item
        return self.replies.pop(key)

    def call(self, method, **params):
        reply = self.receive(self.request(method, **params))
        assert "result" in reply, (method, reply, self.errors[-5:])
        return reply["result"]

    def status(self):
        state = self.call("runtime.status")
        for child in state["children"]:
            pid = child["pid"]
            if pid not in self.children:
                try:
                    self.children[pid] = psutil.Process(pid)
                except psutil.NoSuchProcess:
                    pass
        return state

    def until(self, predicate, timeout=8):
        deadline = time.monotonic()+timeout
        while True:
            state = self.status()
            if predicate(state):
                return state
            if time.monotonic() >= deadline:
                raise AssertionError((state, self.events[-3:], self.errors[-5:], self.call("diagnostics.ipc")))
            time.sleep(0.015)

    def child(self, kind, *, ready=True, different=None):
        def matches(c):
            return (c["kind"] == kind and not c["retired"] and (c["ready"] or not ready)
                    and c["pid"] != different)
        state = self.until(lambda s: any(matches(c) for c in s["children"]))
        return next(c["pid"] for c in state["children"] if matches(c))

    def pet(self, character="anon"):
        def matches(p):
            return p["character"] == character and p["visible"] and p["position"]
        state = self.until(lambda s: any(matches(p) for p in s["pets"]))
        pet = next(p for p in state["pets"] if matches(p))
        return int(pet["instance"].split("-")[-1])

    def logs(self, pid, lane):
        path = self.fixture / f"{pid}.jsonl"
        if not path.exists():
            return []
        raw = path.read_bytes().split(b"\n")[:-1]
        return [msg for channel, msg in map(json.loads, raw) if channel == lane]

    def start(self, pid):
        self.until(lambda _: self.logs(pid, "start"))
        return json.loads(self.logs(pid, "start")[0])

    def write(self, pid, *commands):
        seq = self.seq.setdefault(pid, 0)
        self.seq[pid] += 1
        path = self.fixture / f"{pid}.{seq}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps([dict(line=c) if isinstance(c, str) else c for c in commands]), encoding="utf-8")
        tmp.replace(path)
        return seq

    def event(self, pid, name, data, **overrides):
        start = self.start(pid)
        args = start["args"]
        frame = dict(event=name, data=data, character=args[args.index("--character")+1],
                     costume=args[args.index("--costume")+1], instance=start["id"])
        frame.update(overrides)
        return "NATIVE_EVENT\t" + json.dumps(frame)

    def recorded(self, pid, lane, prefix):
        return [line for line in self.logs(pid, lane) if line.startswith(prefix)]

    def wait_line(self, pid, lane, prefix, count=1):
        self.until(lambda _: len(self.recorded(pid, lane, prefix)) >= count)
        return self.recorded(pid, lane, prefix)[count-1]

    def managed(self, pid, command, body="", *, key=None):
        if key is None:
            key = next(self.ids)
        request = dict(version=1, id=key, method="settings.command", params=dict(command=command, body=body))
        self.write(pid, "RUNTIME\t" + json.dumps(request))
        def replies():
            return [json.loads(raw.partition("\t")[2]) for raw in self.recorded(pid, "stdin", "RUNTIME\t")]
        self.until(lambda _: any(frame.get("id") == key for frame in replies()))
        return next(frame for frame in replies() if frame.get("id") == key)

    def applied(self, pid, patch, *, operation=None):
        op = operation or f"test-{next(self.ids)}"
        result = self.managed(pid, "SETTINGS", json.dumps(dict(patch, screen_settings_operation=op)))
        acks = [json.loads(raw.partition("\t")[2]) for raw in self.recorded(pid, "stdin", "SCREEN_SETTINGS_ACK\t")]
        ack = next(item for item in reversed(acks) if item["operation"] == op)
        assert ack["accepted"] == ("result" in result)
        return ack

    def compact_frames(self, pid, command=None, character=None):
        frames = [json.loads(line) for line in self.logs(pid, "stdin")]
        return [f for f in frames if f["kind"] == "compact" and
                (command is None or f["command"] == command) and
                (character is None or f["character"] == character)]

    def compact_wait(self, pid, command, count=1):
        self.until(lambda _: len(self.compact_frames(pid, command)) >= count)
        return self.compact_frames(pid, command)[count-1]

    def saved(self):
        return json.loads((self.root / "config.json").read_text(encoding="utf-8"))

    def stop(self):
        if self.proc.poll() is None and not self.proc.stdin.closed:
            try:
                self.call("runtime.shutdown")
            except (BrokenPipeError, AssertionError):
                if self.proc.wait(timeout=3) != self.expected_exit:
                    raise
        assert self.proc.wait(timeout=10) == self.expected_exit, self.errors[-6:]
        self.reader.join(2)
        self.logger.join(2)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            pipe.close()
        assert not any(p.is_running() for p in self.children.values())


@contextmanager
def running(folder, *, options=(), plugin_home=None, session=None, ipc_directory=None, **kwargs):
    host = Host(install(folder, **kwargs), options, plugin_home=plugin_home, session=session,
                ipc_directory=ipc_directory)
    try:
        yield host
    finally:
        try:
            host.stop()
        finally:
            if host.proc.poll() is None:
                host.proc.kill()
                host.proc.wait(5)
