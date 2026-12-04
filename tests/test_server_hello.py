"""Authenticated reconnects to a temporary, pinned loopback hub."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_huddle import __version__, pairing, tlspin
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import MAX_FRAME
from agent_huddle.server import PairingServer


class HelloTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cert, self.key = root / "cert.pem", root / "key.pem"
        self.der = tlspin.create(self.cert, self.key)
        self.store = PairingStore(root / "network.sqlite3")
        self.store.initialize()
        hub = self.listener()
        self.limits = hub.limits
        self.address = hub.server_address[:2]
        self.grant = dict(roles=["builder"], channels=None, default_channel="work",
                          aliases={"codex": "builder"}, send_allowed=False)

    def listener(self, *, limits=None):
        hub = PairingServer(("127.0.0.1", 0), cert_file=self.cert, key_file=self.key, store=self.store, limits=limits)
        self.addCleanup(hub.server_close)
        thread = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(hub.shutdown)
        return hub

    def paired(self, ip="127.0.0.1", cidr="127.0.0.0/8"):
        code = self.store.create_invite(name="laptop", project="demo", **self.grant, repo_ids=["hub.test/a/project"],
                                        addresses=[pairing.format_address(*self.address)], from_cidr=cidr)
        pin, nonce = pairing.fingerprint(self.der), pairing.new_nonce()
        proof = pairing.client_proof(pairing.invite_key(code), pin, nonce)
        return self.store.redeem(peer_ip=ip, fingerprint=pin, nonce=nonce, proof=proof)

    def hello(self, body=b"{}", authorization=(), *, operation="hello", address=None, **headers):
        client = http.client.HTTPSConnection(*(address or self.address),
                                             context=tlspin.pinned_context(self.der), timeout=5)
        try:
            client.connect()
            tlspin.check_pin(client.sock, self.der)
            client.putrequest("POST", "/v1/" + operation)
            defaults = {"X-Huddle-Protocol": "1", "Content-Type": "application/json", "Content-Length": str(len(body))}
            for key, value in {**defaults, **headers}.items():
                client.putheader(key, value)
            for value in authorization:
                client.putheader("Authorization", value)
            client.endheaders(body)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_reconnect_returns_only_the_documented_identity_and_grant(self):
        paired = self.paired()
        expected = {"hub_id": paired["hub_id"], "project": "demo", "grant": self.grant,
                    "protocol": 1, "server_version": __version__}
        auth = ["Bearer " + paired["credential"]]
        for _ in range(2):
            self.assertEqual(self.hello(b"{ \n }", auth), (200, expected))
        self.store.revoke(paired["machine_id"], project="demo")
        self.assertEqual(self.hello(authorization=auth), (401, {"error": "machine authentication refused"}))

    def test_hello_requires_one_bearer_and_checks_the_transport_peer(self):
        auth = "Bearer " + self.paired()["credential"]
        refused = (401, {"error": "machine authentication refused"})
        for values in ([], ["Basic fixture"], ["Bearer "], ["Bearer fixture"], [auth, auth]):
            with self.subTest(count=len(values)):
                self.assertEqual(self.hello(authorization=values), refused)
        restricted = self.paired("192.0.2.9", "192.0.2.0/24")
        self.assertEqual(self.hello(authorization=["Bearer " + restricted["credential"]],
                                    **{"X-Forwarded-For": "192.0.2.9"}), refused)

    def test_machine_limit_is_shared_by_all_authenticated_operations(self):
        credential = self.paired()["credential"]
        auth = ["Bearer " + credential]
        with ExitStack() as occupied:
            for _ in range(16):
                occupied.enter_context(self.limits.machine_request(credential))
            for operation in ("hello", "join", "send", "inbox", "show", "ack"):
                with self.subTest(operation=operation):
                    self.assertEqual(self.hello(authorization=auth, operation=operation),
                                     (429, {"error": "machine request limit reached"}))
            self.assertEqual(self.hello(authorization=["Bearer invalid"])[0], 401)
        self.assertEqual(self.hello(authorization=auth)[0], 200)

    def test_machine_slots_use_the_full_credential_and_release_after_errors(self):
        credential = self.paired()["credential"]
        auth = ["Bearer " + credential]
        other_secret = credential[:-1] + ("1" if credential[-1] == "0" else "0")
        with ExitStack() as occupied:
            for _ in range(15):
                occupied.enter_context(self.limits.machine_request(credential))
            self.assertEqual(self.hello(b"[]", auth)[0], 400)
            self.assertEqual(self.hello(authorization=auth)[0], 200)
            with self.limits.machine_request(credential):
                self.assertEqual(self.hello(authorization=["Bearer " + other_secret])[0], 401)

    def test_two_listeners_share_the_last_machine_slot(self):
        second = self.listener(limits=self.limits).server_address[:2]
        credential = self.paired()["credential"]
        auth = ["Bearer " + credential]
        entered, finish = threading.Event(), threading.Event()
        authenticate = self.store.authenticate

        def pause_request(*args, **kwargs):
            entered.set()
            if not finish.wait(5):
                raise RuntimeError("test request was not released")
            return authenticate(*args, **kwargs)

        with ExitStack() as occupied, ThreadPoolExecutor(1) as client:
            for _ in range(15):
                occupied.enter_context(self.limits.machine_request(credential))
            with patch.object(self.store, "authenticate", side_effect=pause_request):
                in_flight = client.submit(self.hello, authorization=auth)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(self.hello(authorization=auth, address=second)[0], 429)
                finally:
                    finish.set()
                self.assertEqual(in_flight.result(timeout=5)[0], 200)
            self.assertEqual(self.hello(authorization=auth, address=second)[0], 200)

    def test_hello_requires_an_empty_object_and_respects_the_http_limits(self):
        auth = ["Bearer " + self.paired()["credential"]]
        for invalid in (b"", b"null", b"[]", b'{"project":"demo"}', b"invalid", b"\xff"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.hello(invalid, auth)[0], 400)
        for headers, status in (({"Origin": "https://fixture.test"}, 403),
                                ({"Content-Type": "text/plain"}, 415),
                                ({"X-Huddle-Protocol": "2"}, 400),
                                ({"Transfer-Encoding": "chunked"}, 400),
                                ({"Content-Length": str(MAX_FRAME + 1)}, 413)):
            with self.subTest(headers=headers):
                self.assertEqual(self.hello(authorization=auth, **headers)[0], status)
