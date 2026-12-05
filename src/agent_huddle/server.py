"""The v1 pairing and machine-authenticated endpoints for one fixed hub address."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import select
import socket
import socketserver
import ssl
import threading

from . import __version__, pairing, tlspin
from .grants import CREDENTIAL
from .netlease import lease_v1, valid_attachment
from .netapi import MAX_FRAME, TRANSPORT_OWNERSHIP, V1_OPERATIONS, PairRateLimiter, WireError, _json_request, pair_v1
from .netmail import mail_v1, wait_v1, wake_request_v1
from .netseats import channels_v1, join_v1, roster_v1


_BIND_NETWORKS = tuple(map(ipaddress.ip_network, (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "169.254.0.0/16", "::1/128", "fc00::/7",
)))
_MACHINE_PATHS = {"/v1/" + name for name in V1_OPERATIONS if name != "pair"}


def bind_address(host: str) -> str:
    """Validate an operator-selected address without binding a socket or resolving a name."""
    if type(host) is not str:
        raise ValueError("the hub needs a numeric address")
    ip = ipaddress.ip_address(host)
    if "%" in host or not any(ip in network for network in _BIND_NETWORKS):
        raise ValueError("the hub needs an explicit loopback, LAN or private overlay address")
    return str(ip)


class HubLimits:
    """Rate and connection limits shared by all listeners of the same foreground hub."""

    def __init__(self):
        self.pairing = PairRateLimiter()
        self._lock = threading.Lock()
        self._connections = 0
        self._by_source = {}
        self._by_credential = {}

    def acquire(self, source):
        with self._lock:
            count = self._by_source.get(source, 0)
            if self._connections >= 128 or count >= 16:
                return False
            self._connections += 1
            self._by_source[source] = count + 1
            return True

    def release(self, source):
        with self._lock:
            self._connections -= 1
            self._by_source[source] -= 1
            if not self._by_source[source]:
                del self._by_source[source]

    @contextmanager
    def machine_request(self, credential, *, wake_source=None):
        """Reserve a slot for this full bearer across listeners. The operation still authenticates it."""
        if not isinstance(credential, str) or not CREDENTIAL.fullmatch(credential):
            yield
            return
        digest = hashlib.sha256(credential.encode("ascii")).digest()
        with self._lock:
            count = self._by_credential.get(digest, 0)
            if count >= 16:
                raise WireError(429, "machine request limit reached")
            # Passive listeners must leave capacity for the very send, lease and leave requests that wake them.
            # The current connection is already counted by acquire(); the current credential slot is not.
            if wake_source is not None and (count >= 12 or self._by_source.get(wake_source, 0) > 12
                                            or self._connections > 120):
                raise WireError(429, "wake listener limit reached")
            self._by_credential[digest] = count + 1
        try:
            yield
        finally:
            with self._lock:
                self._by_credential[digest] -= 1
                if not self._by_credential[digest]:
                    del self._by_credential[digest]


class PairingServer(ThreadingHTTPServer):
    """Serve pairing and reconnects using an initialized store and the specified certificate and key."""

    def __init__(self, address, *, cert_file, key_file, store, limits=None):
        host, port = address
        host = bind_address(host)
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        der = tlspin.load_certificate(cert_file)
        self.tls = tlspin.server_context(cert_file, key_file)
        if der != tlspin.load_certificate(cert_file):
            raise ValueError("the hub certificate changed while opening the listener")
        self.fingerprint = pairing.fingerprint(der)
        self.store = store
        self.limits = HubLimits() if limits is None else limits
        super().__init__((host, port), _Request)

    def server_bind(self):
        # HTTPServer asks DNS for its own name. The operator already supplied the fixed numeric address.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        source = client_address[0]
        if not self.limits.acquire(source):
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.limits.release(source)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.limits.release(client_address[0])

    def finish_request(self, request, client_address):
        request.settimeout(5)
        try:
            with self.tls.wrap_socket(request, server_side=True) as connection:
                self.RequestHandlerClass(connection, client_address, self)
                # Complete the write side before closing a request with unread body bytes.
                try:
                    connection.shutdown(socket.SHUT_WR)
                except OSError as error:
                    if error.errno != errno.ENOTCONN:
                        raise
        except (ssl.SSLError, TimeoutError, ConnectionError):
            return  # An incomplete handshake or disconnected client has no HTTP response.


class _Request(BaseHTTPRequestHandler):
    # Flush response headers and the short JSON body together, including early HTTP refusals.
    wbufsize = 65536

    def log_message(self, format, *args):
        # The default log includes the raw request line. Pairing must not log any client-supplied fields.
        pass

    def _reply(self, status, result):
        body = json.dumps(result, separators=(",", ":")).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Huddle-Protocol", "1")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler's errors can include the supplied method or request line.
        if code == 501:
            self._reply(405, {"error": "method must be POST"})
        else:
            self._reply(code, {"error": "invalid HTTP request"})

    def do_POST(self):
        with ExitStack() as request:
            try:
                if self.path == "/v1/pair":
                    result = pair_v1(self._read_body, peer_ip=self.client_address[0],
                                     fingerprint=self.server.fingerprint, store=self.server.store,
                                     limiter=self.server.limits.pairing)
                elif self.path in _MACHINE_PATHS:
                    credential = self._bearer()
                    wake_source = self.client_address[0] if self.path == "/v1/wake-request" else None
                    request.enter_context(self.server.limits.machine_request(credential, wake_source=wake_source))
                    result = self._machine_operation(credential)
                else:
                    raise WireError(404, "unknown operation")
            except WireError as error:
                self._reply(error.status, {"error": str(error)})
            else:
                self._reply(200, result)
            self.wfile.flush()  # Hold the slot until the buffered response is written.

    def _bearer(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) == 1:
            scheme, _, token = headers[0].partition(" ")
            if scheme.lower() == "bearer":
                return token.lstrip(" ")
        return None

    def _machine_operation(self, credential):
        body = self._read_body()
        peer = self.client_address[0]
        attachments = self.headers.get_all("X-Huddle-Attachment", [])
        if len(attachments) > 1 or attachments and not valid_attachment(attachments[0]):
            raise WireError(400, "invalid attachment header")
        attachment = attachments[0] if attachments else None
        if self.path == "/v1/roster":
            return roster_v1(body, credential=credential, peer_ip=peer, store=self.server.store)
        if self.path == "/v1/join":
            return join_v1(body, credential=credential, peer_ip=peer, store=self.server.store, attachment=attachment)
        if self.path not in ("/v1/hello", "/v1/capabilities"):
            keys = self.headers.get_all("X-Huddle-Seat-Key", [])
            if len(keys) > 1:
                raise WireError(403, "one chat seat key is required")
            auth = dict(key=keys[0] if keys else None, credential=credential, peer_ip=peer, store=self.server.store,
                        attachment=attachment)
            if self.path == "/v1/channels":
                return channels_v1(body, **auth)
            if self.path == "/v1/wake-request":
                return wake_request_v1(body, check_peer=self._wait_peer, **auth)
            if self.path == "/v1/wait":
                return wait_v1(body, pause=self._wait_peer, **auth)
            if self.path == "/v1/lease":
                return lease_v1(body, **auth)
            return mail_v1(self.path[4:], body, **auth)
        principal = self.server.store.authenticate(credential, peer_ip=peer)
        if self.path == "/v1/capabilities":
            if _json_request(body) != {}:
                raise WireError(400, "capabilities requires an empty object")
            return {"project": principal["project"], "protocol": 1, "server_version": __version__,
                    "transports": list(TRANSPORT_OWNERSHIP), "seat_ownership_by_transport": TRANSPORT_OWNERSHIP,
                    "network_operations": V1_OPERATIONS, "send_allowed": principal["send_allowed"]}
        if _json_request(body) != {}:
            raise WireError(400, "hello requires an empty object")
        grant = {key: principal[key] for key in ("roles", "channels", "aliases", "default_channel", "send_allowed")}
        return {"hub_id": principal["hub_id"], "project": principal["project"], "grant": grant,
                "server_version": __version__, "protocol": 1}

    def _wait_peer(self, seconds):
        # A wait consumes one request per TLS connection. EOF or further application bytes end it.
        if not select.select([self.connection], [], [], seconds)[0]:
            return
        timeout = self.connection.gettimeout()
        try:
            self.connection.setblocking(False)
            self.connection.recv(1)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return  # TLS processed a control record without receiving application bytes or EOF.
        finally:
            self.connection.settimeout(timeout)
        raise ConnectionAbortedError("wait connection closed")

    def _read_body(self):
        if "Origin" in self.headers:
            raise WireError(403, "browser origins are refused")
        if self.headers.get_all("X-Huddle-Protocol") != ["1"]:
            raise WireError(400, "unsupported protocol version")
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            raise WireError(415, "content type must be application/json")
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) != 1:
            raise WireError(400, "one content length is required")
        size = lengths[0]
        if not size.isascii() or not size.isdecimal():
            raise WireError(400, "invalid content length")
        size = size.lstrip("0") or "0"
        if len(size) > len(str(MAX_FRAME)) or int(size) > MAX_FRAME:
            raise WireError(413, "request exceeds 512 KiB")
        length = int(size)
        body = self.rfile.read(length)
        if len(body) != length:
            raise WireError(400, "incomplete request")
        return body
