"""Probe the real native host and SQLite with disposable loopback providers.

    python tools/smoke_native_services.py --program native/pet_backend/target/debug/BandoriPet.exe

The driver hosts synthetic OneBot and model peers. No mobile listener, user
data, real credentials, non-loopback traffic or desktop capture is required.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import secrets
import socket
import sqlite3
import tempfile
import time

from aiohttp import ClientSession, ClientTimeout, ClientConnectionError, web

from smoke_native_host import Host, PIXEL, active, prepare, ready


class Peers:
    def __init__(self):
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

    async def start(self):
        app = web.Application()
        app.router.add_get("/onebot", self.onebot)
        app.router.add_post("/v1/chat/completions", self.complete)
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
    assert peers.models.empty() and peers.replies.empty()
    print("OK reminder persisted exactly once and listeners closed", flush=True)


def storage(folder):
    with closing(sqlite3.connect((folder / "data.db").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = db.execute("SELECT content, unread FROM external_chat_messages ORDER BY id").fetchall()
        assert rows == [("unrelated-private-marker", 0), ("onebot-fixture", 1)]
        usage = db.execute("SELECT end_time FROM usage_sessions").fetchall()
        assert len(usage) == 1 and usage[0][0]
    print("OK isolated SQLite, explicit read and usage close", flush=True)


async def run(binary):
    peers = Peers()
    addr = await peers.start()
    try:
        with tempfile.TemporaryDirectory(prefix="Bandori 服务 test ") as tmp:
            folder = Path(tmp)
            env = prepare(folder, None)
            (folder / "events/festival_db.json").write_text('{"festivals":{}}', encoding="utf-8")
            path = folder / "config.json"
            cfg = json.loads(path.read_text(encoding="utf-8"))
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
            finally:
                await asyncio.to_thread(host.close)
            storage(folder)
    finally:
        await peers.runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", required=True, type=Path)
    asyncio.run(run(parser.parse_args().program.resolve(strict=True)))
