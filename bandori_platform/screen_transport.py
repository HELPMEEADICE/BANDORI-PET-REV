"""Screen requests keep urllib's proxy, CONNECT, TLS and response handling.

The resolver runs synchronously on the owning worker: it cannot be cancelled
portably, but cannot outlive its round or start a connection after revocation.
"""
import errno
import http.client
import select
import socket
import ssl
import urllib.request
from functools import partial
from urllib.error import HTTPError
from urllib.parse import urlsplit


def _wait_ready(sock, worker, writing):
    readers, writers = ([], [sock]) if writing else ([sock], [])
    while True:
        ready = select.select(readers, writers, [sock], min(.05, worker._check_live()))
        if any(ready):
            return


class _BoundedIO:
    """Keep makefile()/HTTPResponse buffering and socket lifetime in the stdlib."""
    proxy_setup = False

    def _io(self, call, *args, writing=False):
        while True:
            if writing:
                self.worker._before_write(model_request=not self.proxy_setup)
            else:
                self.worker._check_live()
            try:
                return call(*args)
            except ssl.SSLWantReadError:
                want_write = False
            except ssl.SSLWantWriteError:
                want_write = True
            except BlockingIOError:
                want_write = writing
            _wait_ready(self, self.worker, want_write)

    def recv_into(self, *args):
        return self._io(super().recv_into, *args)

    def sendall(self, data):
        view = memoryview(data).cast("B")
        while view:
            sent = self._io(self.send, view, writing=True)
            if not sent:
                raise ConnectionError("Socket closed during request")
            view = view[sent:]


class _TCP(_BoundedIO, socket.socket):
    pass


class _TLS(_BoundedIO, ssl.SSLSocket):
    pass


class _Connection:
    def __init__(self, *args, worker, **kwargs):
        super().__init__(*args, **kwargs)
        self._worker = worker
        self._create_connection = self._connect_socket

    def _connect_socket(self, address, timeout, source_address):
        addresses = socket.getaddrinfo(*address, 0, socket.SOCK_STREAM)
        self._worker._check()  # DNS may have outlived consent or the deadline.
        last_error = OSError("No usable address")
        for family, kind, proto, _, dest in addresses:
            self._worker._check_live()
            sock = _TCP(family, kind, proto)
            sock.worker = self._worker
            try:
                if source_address:
                    sock.bind(source_address)
                sock.setblocking(False)
                error = sock.connect_ex(dest)
                if error in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR,
                             getattr(errno, "WSAEWOULDBLOCK", errno.EWOULDBLOCK)):
                    _wait_ready(sock, self._worker, True)
                    error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, "Connection failed")
                self._worker._check_live()
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
            except BaseException:
                sock.close()
                raise
        raise last_error

    def _tunnel(self):
        sock = self.sock
        sock.proxy_setup = True
        try:
            return super()._tunnel()
        finally:
            sock.proxy_setup = False


class _HTTP(_Connection, http.client.HTTPConnection):
    pass


class _HTTPS(_Connection, http.client.HTTPSConnection):
    def connect(self):
        http.client.HTTPConnection.connect(self)  # Including stdlib proxy CONNECT.
        self._context.sslsocket_class = _TLS  # The opener and its context are per request.
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._tunnel_host or self.host,
                                              do_handshake_on_connect=False)
        self.sock.worker = self._worker
        self.sock._io(self.sock.do_handshake)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(partial(_HTTP, worker=self.worker), req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(partial(_HTTPS, worker=self.worker), req, context=self._context)


def _origin(url):
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or "\\" in parts.netloc):
        raise ValueError("Model endpoint must be an HTTP(S) origin")
    port = parts.port
    return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == "https" else 80)


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, origin):
        self.origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            allowed = _origin(newurl) == self.origin
        except ValueError:
            allowed = False
        if not allowed:
            raise HTTPError(req.full_url, code, "Model redirect outside authorized origin", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_screen_request(worker, request, timeout):
    origin = _origin(request.full_url)
    http, https = _HTTPHandler(), _HTTPSHandler()
    http.worker = https.worker = worker
    # No file, FTP, or data handlers, including when urllib follows redirects.
    proxies = {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https")}
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(proxies), http, https, _SameOriginRedirect(origin),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                    urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)
