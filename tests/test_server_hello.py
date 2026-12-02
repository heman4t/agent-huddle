"""Authenticated reconnects to a temporary, pinned loopback hub."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from agent_huddle import __version__, pairing, tlspin
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import MAX_FRAME
from agent_huddle.server import PairingServer


class HelloTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cert, key = root / "cert.pem", root / "key.pem"
        self.der = tlspin.create(cert, key)
        self.store = PairingStore(root / "network.sqlite3")
        self.store.initialize()
        hub = PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=key, store=self.store)
        self.addCleanup(hub.server_close)
        thread = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(hub.shutdown)
        self.address = hub.server_address[:2]
        self.grant = dict(roles=["builder"], channels=None, default_channel="work",
                          aliases={"codex": "builder"}, send_allowed=False)

    def paired(self, ip="127.0.0.1", cidr="127.0.0.0/8"):
        code = self.store.create_invite(name="laptop", project="demo", **self.grant, repo_ids=["hub.test/a/project"],
                                        addresses=[pairing.format_address(*self.address)], from_cidr=cidr)
        pin, nonce = pairing.fingerprint(self.der), pairing.new_nonce()
        proof = pairing.client_proof(pairing.invite_key(code), pin, nonce)
        return self.store.redeem(peer_ip=ip, fingerprint=pin, nonce=nonce, proof=proof)

    def hello(self, body=b"{}", authorization=(), **headers):
        client = http.client.HTTPSConnection(*self.address, context=tlspin.pinned_context(self.der), timeout=5)
        try:
            client.connect()
            tlspin.check_pin(client.sock, self.der)
            client.putrequest("POST", "/v1/hello")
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
