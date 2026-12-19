import base64
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import bandori_services.public_network as public_network


_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _TestImageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        self.server.host_headers.append(self.headers.get("Host"))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{self.server.server_port}/secret.png",
            )
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(_PNG_BYTES)))
        self.end_headers()
        self.wfile.write(_PNG_BYTES)

    def log_message(self, _format, *_args):
        pass


class PublicNetworkSecurityTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _TestImageHandler)
        self.server.paths = []
        self.server.host_headers = []
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)

    def _local_endpoint(self):
        return public_network._ResolvedEndpoint(
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            ("127.0.0.1", self.server.server_port),
        )

    def test_rejects_a_host_if_any_dns_answer_is_not_public(self):
        records = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 80)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 80)),
        ]
        with patch("bandori_services.public_network.socket.getaddrinfo", return_value=records):
            with self.assertRaises(PermissionError):
                public_network._resolve_public_endpoints("images.example", 80)

    def test_rejects_multicast_even_when_ipaddress_marks_it_global(self):
        records = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("224.0.0.1", 80)),
        ]
        with patch("bandori_services.public_network.socket.getaddrinfo", return_value=records):
            with self.assertRaises(PermissionError):
                public_network._resolve_public_endpoints("images.example", 80)

    def test_rejects_an_invalid_zero_port(self):
        with self.assertRaisesRegex(ValueError, "invalid port"):
            public_network.open_public_url("http://images.example:0/image.png")

    def test_connects_to_the_exact_validated_endpoint(self):
        endpoint = self._local_endpoint()
        url = f"http://images.example:{self.server.server_port}/image.png"
        with patch("bandori_services.public_network._resolve_public_endpoints", return_value=(endpoint,)):
            response, final_url = public_network.open_public_url(url)
            with response:
                payload = response.read()

        self.assertEqual(payload, _PNG_BYTES)
        self.assertEqual(final_url, url)
        self.assertEqual(self.server.paths, ["/image.png"])
        self.assertEqual(
            self.server.host_headers,
            [f"images.example:{self.server.server_port}"],
        )

    def test_revalidates_and_blocks_a_private_redirect(self):
        endpoint = self._local_endpoint()
        original_resolver = public_network._resolve_public_endpoints

        def resolve(host, port):
            if host == "images.example":
                return (endpoint,)
            return original_resolver(host, port)

        url = f"http://images.example:{self.server.server_port}/redirect"
        with patch("bandori_services.public_network._resolve_public_endpoints", side_effect=resolve):
            with self.assertRaises(PermissionError):
                public_network.open_public_url(url)

        self.assertEqual(self.server.paths, ["/redirect"])

    def test_rejects_loopback_image_url_before_connecting(self):
        url = f"http://127.0.0.1:{self.server.server_port}/private.png"
        with self.assertRaises(PermissionError):
            public_network.open_public_url(url)
        self.assertEqual(self.server.paths, [])


if __name__ == "__main__":
    unittest.main()
