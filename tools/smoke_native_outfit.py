"""Exercise renderer-only outfit snapshots against an isolated loopback model.

    python tools/smoke_native_outfit.py --program native/pet_backend/target/debug/BandoriPet.exe

Uses the same staged assets as smoke_native_host. No real model API keys,
desktop capture, non-loopback requests, or retained renderer images.
"""

import argparse
import base64
import io
import json
import queue
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image

from smoke_native_host import Host, LIVE, PIXEL, prepare, ready


class Vision(BaseHTTPRequestHandler):
    def log_message(self, _message, *_args):
        # Never emit image data, authorization headers or prompts.
        pass

    def do_POST(self):
        try:
            assert self.path == "/v1/chat/completions"
            length = int(self.headers["Content-Length"])
            assert 0 < length <= 10 * 1024 * 1024
            body = json.loads(self.rfile.read(length))
            assert body["stream"] is False
            model = body["model"]
            assert model in {"mock-main", "mock-aux"}
            content = body["messages"][-1]["content"]
            images = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
            assert len(images) == 1
            prefix, data = images[0].split(",", 1)
            assert prefix == "data:image/png;base64"
            with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as image:
                assert image.format == "PNG" and 0 < max(image.size) <= 1024
                assert image.convert("RGBA").getchannel("A").getbbox() is not None
                self.server.received.put((model, image.size))
        except (AssertionError, ValueError, TypeError, IndexError, KeyError, OSError) as error:
            self.server.received.put(("invalid", type(error).__name__))
            self.send_error(400)
            return
        if self.server.fallback and model == "mock-aux":
            self.send_error(400)
            return
        result = {"choices": [{"message": {"role": "assistant", "content": "服装描述：  回环测试服饰"}}]}
        response = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


def exercise(host, folder, server):
    path = folder / "config.json"
    key = LIVE["character"] + "\t" + LIVE["costume"]

    def saved(_status):
        return key in json.loads(path.read_text(encoding="utf-8-sig")).get("outfit_descriptions", {})

    host.wait("pixel_only", lambda s: ready(s, PIXEL))
    host.call("config.patch", changes={
        "llm_live2d_outfit_recognition_enabled": True,
        "llm_api_url": f"http://127.0.0.1:{server.server_port}/v1",
        "llm_api_key": "",
        "llm_model_id": "mock-main",
        "llm_aux_vision_fallback_enabled": True,
        "llm_aux_model_id": "mock-aux",
        "llm_aux_api_url": f"http://127.0.0.1:{server.server_port}/v1",
        "llm_aux_api_key": "",
    })
    time.sleep(0.3)
    assert server.received.empty()
    host.call("config.patch", changes={"models": [PIXEL, LIVE]})
    state = host.wait("renderer_ready", lambda s: ready(s, PIXEL, LIVE))
    assert all("path" not in row for row in state["pets"])
    host.native()
    for expected in (["mock-aux", "mock-main"] if server.fallback else ["mock-aux"]):
        model, size = server.received.get(timeout=20)
        assert model == expected, (model, size)
        print("OK received renderer image", model, size, flush=True)
    host.wait("outfit_saved", saved)
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    assert set(config["outfit_descriptions"]) == {key}
    row = config["outfit_descriptions"][key]
    assert row["description"] == "回环测试服饰"
    assert row["generated_by"] == ("main" if server.fallback else "aux")
    assert len(row["model_fingerprint"]) == 24
    assert not config["screen_awareness_enabled"]
    assert not list((folder / ".cache/native-captures").iterdir())

    host.call("config.patch", changes={"models": [PIXEL]})
    host.wait("live_retired", lambda s: ready(s, PIXEL))
    host.call("config.patch", changes={"models": [PIXEL, LIVE]})
    host.wait("live_reopened", lambda s: ready(s, PIXEL, LIVE))
    time.sleep(1)
    assert server.received.empty()
    assert not list((folder / ".cache/native-captures").iterdir())
    assert json.loads(path.read_text(encoding="utf-8-sig"))["outfit_descriptions"][key] == row
    print("OK fingerprint cache and cleanup", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", required=True, type=Path)
    parser.add_argument("--fallback", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="Bandori 服装 test ") as tmp, HTTPServer(("127.0.0.1", 0), Vision) as web:
        root = Path(tmp)
        env = prepare(root, None)
        (root / "events/festival_db.json").write_text('{"festivals":{}}', encoding="utf-8")
        web.received = queue.Queue()
        web.fallback = args.fallback
        thread = threading.Thread(target=web.serve_forever, daemon=True)
        thread.start()
        try:
            host = Host(args.program.resolve(strict=True), root, env)
            try:
                exercise(host, root, web)
            finally:
                host.close()
        finally:
            web.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


if __name__ == "__main__":
    main()
