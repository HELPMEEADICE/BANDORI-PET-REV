"""Local wire contract shared by the legacy and native workers."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bandori_llm.llm_manager import LLMStreamWorker, ResponsesStreamWorker, NonStreamWorker


@pytest.fixture
def server():
    requests = []
    replies = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append((self.path, self.headers, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            status, data = replies.pop(0)
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}/v1", requests, replies
        finally:
            http.shutdown()
            thread.join()


def test_stream_contract(server):
    url, requests, replies = server
    replies.append((200, (
        'data: {"choices":[{"delta":{"reasoning_content":"考","content":"猫🙂"}}]}\r\n\r\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"total_tokens":9}}\n\n'
        'data: [DONE]\n\n'
    ).encode()))
    worker = LLMStreamWorker(url, "dummy", "deepseek", [], True)
    chunks = []
    worker.chunk_received.connect(lambda *pair: chunks.append(pair))
    worker._stream_once([{"role": "user", "content": "こんにちは"}], False)
    assert chunks == [("", "考"), ("猫🙂", "")]
    assert worker.token_usage["total_tokens"] == 9
    path, headers, body = requests.pop()
    assert path == "/v1/chat/completions"
    assert headers.get_all("Content-Type") == ["application/json"]
    assert headers["Authorization"] == "Bearer dummy"
    assert body.pop("tools") and body.pop("tool_choice") == "auto"
    assert body == {"model": "deepseek", "stream": True, "thinking": {"type": "enabled"},
                    "reasoning_effort": "medium", "messages": [{"role": "user", "content": "こんにちは"}]}


def test_responses_and_nonstream_contract(server):
    url, requests, replies = server
    replies.append((200, b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                    b'data: {"type":"response.completed","response":{"id":"r","usage":{"total_tokens":8}}}\n\n'))
    worker = ResponsesStreamWorker(url, "", "model", [])
    worker._stream_once([], "rules", [], "prev")
    assert worker._full_text == "ok" and worker._response_id == "r"
    assert worker.token_usage["total_tokens"] == 8
    assert requests[0][0] == "/v1/responses"
    assert requests[0][2]["previous_response_id"] == "prev"
    assert "Authorization" not in requests[0][1]
    replies.append((200, b'{"choices":[{"message":{"content":"answer","thinking":"thought"}}]}'))
    plain = NonStreamWorker(url, "", "model", [])
    results = []
    plain.finished.connect(lambda *args: results.append(args))
    plain.run()
    assert results == [("answer", "thought", [])]
