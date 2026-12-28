"""Private loopback fixture for benchmark_mcp.py. No project imports."""

import json
import sys


def reply(request):
    method = request["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "loopback", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        if request["params"]["name"] == "hang":
            return b""
        result = {"content": [{"type": "text", "text": request["params"]["arguments"]["data"]}]}
    else:
        return b""
    return json.dumps(
        {"jsonrpc": "2.0", "id": request["id"], "result": result}, separators=(",", ":")
    ).encode()


def serve():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import socket
    import threading

    class Server(ThreadingHTTPServer):
        connections = 0
        request_queue_size = 128

        def get_request(self):
            conn, addr = super().get_request()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connections += 1
            return conn, addr

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def handle(self):
            try:
                super().handle()
            except (ConnectionError, TimeoutError):
                pass

        def do_DELETE(self):
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = reply(request)
            sse = self.path == "/sse"
            if sse and body:
                body = b"event: message\r\ndata: " + body + b"\r\n\r\n"
            if request.get("params", {}).get("name") == "hang":
                self.connection.settimeout(5)
                self.connection.recv(1)
                self.close_connection = True
                return
            self.send_response(200 if body else 202)
            if request["method"] == "initialize":
                self.send_header("Mcp-Session-Id", "local-benchmark")
            self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with Server(("127.0.0.1", 0), Handler) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        print(http.server_port, flush=True)
        for _ in sys.stdin:
            print(http.connections, flush=True)
        http.shutdown()


if __name__ == "__main__":
    if "--http" in sys.argv:
        serve()
    else:
        for line in sys.stdin.buffer:
            body = reply(json.loads(line))
            if body:
                sys.stdout.buffer.write(body + b"\n")
                sys.stdout.buffer.flush()
