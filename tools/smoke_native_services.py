"""Probe the real native host and SQLite with disposable loopback providers.

    python tools/smoke_native_services.py --program native/pet_backend/target/debug/BandoriPet.exe

The driver hosts synthetic OneBot and model peers. No mobile listener, user
data, real credentials, non-loopback traffic or desktop capture is required.
Pass --audio to play a low-level calibration signal on the default output.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import io
import json
import math
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time
import wave

from aiohttp import ClientSession, ClientTimeout, ClientConnectionError, web

from smoke_native_host import Host, LIVE, PIXEL, active, prepare, ready


def audio_libraries(folder):
    if sys.platform == "win32":
        root = Path(sysconfig.get_path("purelib"))
        for subdir in ["_soundfile_data", "_sounddevice_data/portaudio-binaries"]:
            libs = list((root / subdir).glob("*.dll"))
            assert libs, f"missing audio wheel at {subdir}"
            dest = folder / "lib" / subdir
            dest.mkdir(parents=True)
            for src in libs:
                assert src.resolve(strict=True) == src
                shutil.copy2(src, dest / src.name)


def calibration(seconds=4):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        rate = 44100
        audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        cycle = b"".join(struct.pack("<h", round(300 * math.sin(2 * math.pi * i / 175)))
                         for i in range(175))
        audio.writeframes(cycle * int(seconds * rate // 175))
    return buffer.getvalue()


class Peers:
    def __init__(self, audio):
        self.audio = audio
        self.speech = asyncio.Queue(4)
        self.protocol = []
        self.cancelled = asyncio.Event()
        self.token = secrets.token_hex(24)
        self.connected = asyncio.Queue(4)
        self.replies = asyncio.Queue(8)
        self.models = asyncio.Queue(8)
        self.disconnected = asyncio.Event()

    async def onebot(self, req):
        if req.headers.get("Authorization") != f"Bearer {self.token}" or req.query.get("access_token") != self.token:
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.connected.put_nowait(ws)
        try:
            async for msg in ws:
                self.replies.put_nowait(msg.json())
        finally:
            self.disconnected.set()
        return ws

    async def complete(self, req):
        if req.headers.get("Authorization") != f"Bearer {self.token}":
            return web.Response(status=401)
        data = await req.json()
        model = data["model"]
        message = json.dumps(data["messages"])
        valid = (
            data["stream"] is False
            and "unrelated-private-marker" not in message
            and "tools" not in data
            and (
                (model == "external" and "onebot-fixture" in message)
                or (model == "reminder" and "due-fixture" in message)
            )
        )
        self.models.put_nowait((model, valid))
        return web.json_response({"choices": [{"message": {"role": "assistant", "content": f"{model}-response"}}]})

    async def voice(self, req):
        data = await req.json()
        if data["text"].startswith("mode-"):
            self.protocol.append(data["stream_mode"])
            if data["stream_mode"] == "normal" and data["text"] == "mode-reject":
                return web.Response(status=415)
            if data["stream_mode"] == "normal" and data["text"] == "mode-failure":
                return web.Response(status=500)
            return web.Response(body=calibration(0.25), content_type="audio/wav")
        self.speech.put_nowait((data["text"], Path(data["refer_wav_path"]).stem))
        if data["text"] == "cancel-preview":
            transport = req.transport
            while not transport.is_closing():
                await asyncio.sleep(0.03)
            self.cancelled.set()
            return web.Response(status=408)
        return web.Response(body=calibration(0.35 if data["text"] == "preview" else 4),
                            content_type="audio/wav")

    async def start(self):
        app = web.Application()
        app.router.add_get("/onebot", self.onebot)
        app.router.add_post("/v1/chat/completions", self.complete)
        if self.audio:
            app.router.add_post("/voice/", self.voice)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        return f"127.0.0.1:{self.runner.addresses[0][1]}"


async def probe_http(port, token, kind):
    async with ClientSession(timeout=ClientTimeout(total=4), trust_env=False) as client:
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while True:
            try:
                async with client.get(url + "/health") as resp:
                    assert resp.status == 200
                break
            except ClientConnectionError:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(0.1)
        headers = {"X-Bandori-Token": token}
        path = "/chat-events" if kind == "chat" else "/ai-event"
        async with client.post(url + path, json={"text": "refused"}) as resp:
            assert resp.status == 401
        if kind == "chat":
            event = {"text": "unrelated-private-marker", "platform": "isolated",
                     "thread_id": "other", "message_id": "fixed", "chat_type": "private"}
            for duplicate in (False, True):
                async with client.post(url + path, json=event, headers=headers) as resp:
                    assert resp.status == 200
                    result = (await resp.json())["result"]
                    assert bool(result.get("duplicate")) == duplicate
                    assert result["unread"]["total_unread"] == 1
            async with client.post(url + "/chat-read", json={}, headers=headers) as resp:
                assert resp.status == 200
                assert (await resp.json())["result"]["marked_read"] == 1
        else:
            async with client.post(url + path, json={"text": "local-ai"}, headers=headers) as resp:
                assert resp.status == 200 and (await resp.json())["ok"]
    print("OK authenticated", kind, flush=True)


def poses(host):
    host.events.clear()
    for role in [PIXEL, LIVE]:
        host.call("pet.control", character=role["character"], command="status")
    deadline = time.monotonic() + 3
    result = {}
    while len(result) < 2:
        host.call("runtime.status")
        for msg in host.events:
            if msg["event"] == "pet.event" and msg["data"]["event"] == "status":
                event = msg["data"]
                role = event["character"]
                assert role not in result
                result[role] = event["data"]["mouth"]
        host.events.clear()
        if time.monotonic() > deadline:
            raise TimeoutError(("pet status", result))
        if len(result) < 2:
            time.sleep(0.01)
    assert result[LIVE["character"]] == [0, 0]
    return result[PIXEL["character"]]


def playback(host, folder):
    deadline = time.monotonic() + 5
    while poses(host)[0] <= 0:
        if time.monotonic() > deadline:
            raise TimeoutError("no active lip pose")
        time.sleep(0.02)
    host.native()
    if sys.platform == "win32":
        expected_dir = folder / "lib/_sounddevice_data/portaudio-binaries"
        paths = [Path(m.path) for m in host.owner.memory_maps()]
        assert any(p.name.lower().startswith("libportaudio") and p.parent == expected_dir for p in paths)
    time.sleep(0.8)
    active_mouth = poses(host)
    assert active_mouth[0] > 0
    start = time.monotonic()
    host.call("config.patch", changes={"tts_enabled": False})
    while poses(host) != [0, 0]:
        if time.monotonic() - start >= 0.75:
            raise TimeoutError("no neutral pose on TTS cancellation")
        time.sleep(0.01)
    reset = time.monotonic() - start
    assert reset < 0.75
    stats = host.call("diagnostics.ipc")
    for key in ["dropped_reliable", "dropped_transient", "event_overflow", "read_errors", "publish_errors"]:
        assert stats[key] == 0, stats
    print("OK native speech, one targeted pet", active_mouth, "reset seconds", round(reset, 4), flush=True)


async def preview(host, binary, folder, env, peers, url):
    devices = await asyncio.to_thread(host.call, "audio.list_devices")
    assert isinstance(devices, list)
    assert all(device["id"].startswith("mic:") and device["id"][4:].strip()
               and device["name"].strip() for device in devices)
    assert len({device["id"] for device in devices}) == len(devices)
    print("OK input device enumeration without recording, count", len(devices), flush=True)
    # Complete one audition through the controller and one via the exact
    # offline pipe adapter used by Qt. Neither route updates the active pet.
    character = PIXEL["character"]
    params = dict(text="preview", character=character,
                  config=dict(tts_api_url=url, tts_reference_character=character,
                              tts_preset="irodori", tts_streaming=False,
                              tts_translate_to_selected_language=False))
    host.events.clear()
    assert await asyncio.to_thread(host.call, "audio.test_speech", **params) is True
    assert await asyncio.wait_for(peers.speech.get(), timeout=3) == ("preview", character)
    assert [m["id"] for m in host.events if m["event"] == "audio.started"] == [host.counter]
    assert await asyncio.to_thread(poses, host) == [0, 0]

    # Whole-file responses to streaming requests are valid. Temporary server
    # errors must not permanently change subsequent protocol negotiation.
    for text, sequence in [("mode-plain", ["normal"]), ("mode-failure", ["normal", "close"]),
                           ("mode-reject", ["normal", "close"]), ("mode-reuse", ["close"])]:
        peers.protocol.clear()
        host.events.clear()
        assert await asyncio.to_thread(host.call, "audio.test_speech", text=text, character=character,
                                       config=dict(params["config"], tts_streaming=True)) is True
        assert peers.protocol == sequence
        assert [m["id"] for m in host.events if m["event"] == "audio.started"] == [host.counter]
    print("OK whole-file streaming, transient rejection, bounded incompatibility cache", flush=True)

    # Run the Qt adapter in the staged directory. The host receives neither
    # credentials nor test text via argv or the filesystem.
    code = """
import json, sys
from PySide6.QtCore import QCoreApplication, QTimer
from bandori_audio.preview import SpeechPreview

events = []
app = QCoreApplication([])
worker = SpeechPreview(parent=app, **json.load(sys.stdin))
worker.playing.connect(lambda: events.append(True))
worker.error.connect(events.append)
worker.finished.connect(app.quit)
QTimer.singleShot(7000, worker.cancel)
worker.start()
app.exec()
assert worker.wait(2000)
assert events == [True]
"""
    helper_env = dict(env, BANDORI_HOST=str(binary), QT_QPA_PLATFORM="offscreen")
    result = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", code], cwd=folder,
                                     env=helper_env, input=json.dumps(params).encode(), timeout=12,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert await asyncio.wait_for(peers.speech.get(), timeout=3) == ("preview", character)

    # Start another offline request, then lose the owner during synthesis.
    # EOF must immediately close the socket and reap the helper.
    params["text"] = "cancel-preview"
    child = await asyncio.create_subprocess_exec(binary, "--test-speech", folder, cwd=folder, env=env,
                                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        request = dict(version=1, id=42, method="audio.test_speech", params=params)
        child.stdin.write(b"RUNTIME\t" + json.dumps(request).encode() + b"\n")
        await child.stdin.drain()
        assert await asyncio.wait_for(peers.speech.get(), timeout=5) == ("cancel-preview", character)
        child.stdin.close()
        assert await asyncio.wait_for(child.wait(), timeout=3) == 0
        response = await child.stdout.readline()
        assert json.loads(response.split(b"\t", 1)[1])["error"]["code"] == "cancelled"
        await asyncio.wait_for(peers.cancelled.wait(), timeout=3)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    print("OK managed preview, offline Qt preview and offline owner loss", flush=True)


async def exercise(host, folder, peers, ports):
    async def wait(label, predicate):
        return await asyncio.to_thread(host.wait, label, predicate)

    async def change(**changes):
        return await asyncio.to_thread(host.call, "config.patch", changes=changes)

    def config():
        return json.loads((folder / "config.json").read_text(encoding="utf-8-sig"))

    def usage_started(_status):
        with closing(sqlite3.connect((folder / "data.db").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT count(*) FROM usage_sessions WHERE end_time IS NULL").fetchone()[0] == 1

    if peers.audio:
        await wait("pixel_live2d", lambda s: ready(s, PIXEL, LIVE))
        await asyncio.to_thread(host.call, "runtime.subscribe", topics=["pet.event"])
        assert await asyncio.to_thread(poses, host) == [0, 0]
    else:
        await wait("pixel", lambda s: ready(s, PIXEL))
    await probe_http(ports[0], peers.token, "ai")
    await probe_http(ports[1], peers.token, "chat")
    await change(napcat_enabled=True)
    ws = await asyncio.wait_for(peers.connected.get(), timeout=12)
    event = dict(post_type="message", message_type="private", self_id=321, user_id=7, message_id=41,
                 message="onebot-fixture", raw_message="onebot-fixture", sender={"nickname": "fixture"})
    await ws.send_json(event)
    await ws.send_json(event)
    assert await asyncio.wait_for(peers.models.get(), timeout=12) == ("external", True)
    action = await asyncio.wait_for(peers.replies.get(), timeout=12)
    assert action["action"] == "send_private_msg" and action["params"]["user_id"] == 7
    assert action["params"]["message"].endswith("external-response")
    await asyncio.sleep(0.4)
    assert peers.models.empty() and peers.replies.empty()
    await change(napcat_enabled=False)
    await asyncio.wait_for(peers.disconnected.wait(), timeout=6)
    print("OK scoped OneBot reply, duplicate suppression and shutdown", flush=True)

    at = datetime.now() - timedelta(seconds=2)
    alarm = {"time": at.strftime("%H:%M"), "id": "test", "enabled": True,
             "next_at": at.isoformat(timespec="seconds"), "description": "due-fixture",
             "repeat_days": [], "character": PIXEL["character"]}
    await change(alarms=[alarm], compact_ai_window_enabled=True, compact_ai_window_auto_hide=True)
    assert await asyncio.wait_for(peers.models.get(), timeout=12) == ("reminder", True)
    if peers.audio:
        assert await asyncio.wait_for(peers.speech.get(), timeout=10) == ("reminder-response", PIXEL["character"])
        await asyncio.to_thread(playback, host, folder)
    await wait("native_reminder", lambda s: active(s, "compact"))
    saved = config()["alarms"][0]
    assert saved["enabled"] is False and saved["last_triggered_at"]
    await wait("one_open_usage_session", usage_started)
    await asyncio.to_thread(host.native)
    await change(ai_status_port_enabled=False, chat_integration_enabled=False)
    await asyncio.sleep(0.4)
    for port in ports:
        with socket.socket() as listener:
            listener.settimeout(1)
            assert listener.connect_ex(("127.0.0.1", port)) != 0
    assert peers.models.empty() and peers.replies.empty() and peers.speech.empty()
    print("OK reminder persisted exactly once and listeners closed", flush=True)


def storage(folder):
    with closing(sqlite3.connect((folder / "data.db").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = db.execute("SELECT content, unread FROM external_chat_messages ORDER BY id").fetchall()
        assert rows == [("unrelated-private-marker", 0), ("onebot-fixture", 1)]
        usage = db.execute("SELECT end_time FROM usage_sessions").fetchall()
        assert len(usage) == 1 and usage[0][0]
    print("OK isolated SQLite, explicit read and usage close", flush=True)


async def run(binary, audio):
    peers = Peers(audio)
    addr = await peers.start()
    try:
        with tempfile.TemporaryDirectory(prefix="Bandori 服务 test ") as tmp:
            folder = Path(tmp)
            env = prepare(folder, None)
            (folder / "events/festival_db.json").write_text('{"festivals":{}}', encoding="utf-8")
            path = folder / "config.json"
            cfg = json.loads(path.read_text(encoding="utf-8"))
            if audio:
                audio_libraries(folder)
                cfg.update(models=[PIXEL, LIVE], tts_enabled=True, tts_preset="irodori",
                           tts_api_url=f"http://{addr}/voice", tts_streaming=False,
                           tts_translate_to_selected_language=False)
            with socket.socket() as ai, socket.socket() as chat:
                for sock in (ai, chat):
                    sock.bind(("127.0.0.1", 0))
                ports = [s.getsockname()[1] for s in (ai, chat)]
                cfg.update(
                    ai_status_port_enabled=True, ai_status_port=ports[0], ai_status_token=peers.token,
                    chat_integration_enabled=True, chat_integration_port=ports[1], chat_integration_token=peers.token,
                    ai_event_overlay_enabled=False, chat_integration_overlay_enabled=False,
                    napcat_ws_url=f"ws://{addr}/onebot", napcat_access_token=peers.token,
                    napcat_reply_character=PIXEL["character"], napcat_auto_reply_enabled=True,
                    napcat_reply_private=True, napcat_save_policy="all",
                    llm_api_url=f"http://{addr}/v1", llm_api_key=peers.token, llm_model_id="external",
                    llm_aux_api_url=f"http://{addr}/v1", llm_aux_api_key=peers.token, llm_aux_model_id="reminder",
                )
                path.write_text(json.dumps(cfg), encoding="utf-8")
            host = Host(binary, folder, env)
            try:
                await exercise(host, folder, peers, ports)
                if audio:
                    await preview(host, binary, folder, env, peers, cfg["tts_api_url"])
            finally:
                await asyncio.to_thread(host.close)
            storage(folder)
    finally:
        await peers.runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", required=True, type=Path)
    parser.add_argument("--audio", action="store_true", help="test native audio output with a quiet signal")
    args = parser.parse_args()
    asyncio.run(run(args.program.resolve(strict=True), args.audio))
