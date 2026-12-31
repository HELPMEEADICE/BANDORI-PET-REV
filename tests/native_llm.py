"""Private HTTP fixture for the production Rust chat and prompt paths."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading


REPO = Path(__file__).resolve().parents[1]


def executable(name):
    directory = Path(os.environ.get("CARGO_TARGET_DIR") or REPO / "native/chat/target")
    program = directory / "debug/examples" / (name + (".exe" if os.name == "nt" else ""))
    if not program.is_file():
        raise FileNotFoundError(
            f"Missing {program}. Build the pet-agent-cli binaries and the "
            "chat-services llm_probe and pet-agent agent_probe examples before testing."
        )
    return program.resolve()


def run_probe(program, value, *args):
    with TemporaryDirectory(prefix="pet 试验 ") as directory:
        env = {k: v for k, v in os.environ.items()
               if not k.lower().endswith("_proxy") and not k.startswith("BANDORI_")}
        env.update(BANDORI_PET_DATA_DIR=directory, BANDORI_PET_ROOT=directory,
                   NO_PROXY="127.0.0.1,localhost")
        result = subprocess.run(
            [executable(program), *args], input=json.dumps(value) + "\n", env=env, cwd=directory,
            timeout=22, encoding="utf-8", capture_output=True,
        )
        if result.returncode:
            raise AssertionError(f"{program} failed ({result.returncode})\n{result.stderr}")
        return json.loads(result.stdout)


def agent(*operation, assets=REPO):
    return run_probe("agent_probe", operation, assets)


def chat_frame(text, **delta):
    return {"choices": [{"delta": {"content": text, **delta}, "finish_reason": "stop"}]}


def chat_call(name, arguments="{}", call_id="call", **extra):
    call = {"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
    return {"choices": [{"delta": {"tool_calls": [call], **extra}, "finish_reason": "tool_calls"}]}


def responses_call(name, arguments="{}", call_id="call", **extra):
    return {"type": "response.output_item.done", "output_index": 0,
            "item": {"type": "function_call", "call_id": call_id,
                     "name": name, "arguments": arguments, **extra}}


def completed(**response):
    return {"type": "response.completed", "response": response}


def stream_events(handle):
    while True:
        event = handle.receive()
        yield event
        if event[0] != "delta":
            return


def sse(*events):
    return (200, ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode())


def plain(body, status=200):
    return status, json.dumps(body).encode()


@contextmanager
def fixture(*replies):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.respond(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

        def do_GET(self):
            self.respond(None)

        def respond(self, body):
            index = len(requests)
            requests.append((self.path, self.headers, body))
            status, data = replies[index] if index < len(replies) else (500, b"unexpected request")
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield http.server_port, requests
        finally:
            http.shutdown()
            thread.join()


class Turn:
    def __init__(self, *replies, **config):
        with fixture(*replies) as (port, self.requests):
            result = run_probe("llm_probe", dict(config, port=port))
        self.terminal = result["terminal"]
        self.cancel_ms = result["cancel_ms"]
        self.mcp_calls = result["mcp_calls"]
        self.events = result["events"]
        self.published = [e["published"] for e in self.events if "published" in e]
        self.warnings = [e["warning"] for e in self.events if "warning" in e]
        self.alarms = result["alarms"]
        self.pomodoros = result["pomodoros"]
        self.show_reasoning = result["show_reasoning"]
        self.deltas = [e["delta"] for e in self.events if "delta" in e]
        self.messages = [e["assistant"] for e in self.events if "assistant" in e]
        self.history = result["history"]
        self.bodies = [r[2] for r in self.requests]
        if len(self.requests) > len(replies):
            raise AssertionError("Unexpected extra request")

    @property
    def last(self):
        if self.terminal != "done" or not self.messages:
            raise AssertionError(f"No completed message, terminal was {self.terminal}, events {self.events}")
        return self.messages[-1]

    @property
    def trace(self):
        return self.last["tool_trace"]
