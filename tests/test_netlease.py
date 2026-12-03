"""Remote adapter attachment generations on a disposable mailbox."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_huddle import netlease, netmail, netseats, pairing
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import WireError


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "mailbox"
        create_configuration(self.root, "demo", ["builder", "reader"])
        with closing(Mailbox(self.root, load_configuration(self.root))):
            pass
        store = PairingStore(self.root / "network.sqlite3")
        store.initialize()
        code = store.create_invite(name="machine", project="demo", roles=["builder"], channels=["work"],
                                   default_channel="work", aliases={}, repo_ids=[], send_allowed=True,
                                   addresses=["127.0.0.1:8770"])
        nonce, fp = pairing.new_nonce(), bytes(32)
        machine = store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                               proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))
        self.auth = dict(store=store, credential=machine["credential"], peer_ip="127.0.0.1")
        self.key = "m1-" + "A" * 26
        self.old, self.new = "a" * 32, "b" * 32

    def join(self, generation, key=None):
        return netseats.join_v1(json.dumps({"role": "builder", "key": key or self.key}).encode(),
                               attachment=generation, **self.auth)

    def lease(self, generation, active):
        raw = json.dumps({"agent": "builder-work", "active": active}).encode()
        return netlease.lease_v1(raw, attachment=generation, key=self.key, **self.auth)

    def inbox(self, generation, key=None):
        return netmail.mail_v1("inbox", b'{"agent":"builder-work"}', attachment=generation,
                               key=key or self.key, **self.auth)

    def test_legacy_join_and_same_key_reattach_keep_the_live_generation(self):
        self.join(None)
        self.assertEqual(self.inbox(None)["messages"], [])
        self.join(self.old)
        self.join(self.old)  # Retrying a lost join response keeps its generation.
        self.join(self.new)
        for call in (lambda: self.join(None), lambda: self.join(self.old),
                     lambda: self.lease(self.old, False), lambda: self.lease(self.old, True),
                     lambda: self.inbox(None), lambda: self.inbox(self.old)):
            with self.assertRaises(WireError):
                call()
        self.assertEqual(self.lease(self.new, True), {"project": "demo", "identity": "builder-work", "active": True})
        self.assertEqual(self.inbox(self.new)["messages"], [])

    def test_clean_exit_fences_idle_calls_and_allows_immediate_same_machine_takeover(self):
        self.join(self.old)
        self.assertFalse(self.lease(self.old, False)["active"])
        for call in (lambda: self.lease(self.old, True), lambda: self.inbox(self.old),
                     lambda: self.join(self.old), lambda: self.join(None)):
            with self.assertRaises(WireError):
                call()
        replacement = "m1-" + "B" * 26
        receipt = self.join(self.new, key=replacement)
        self.assertEqual(receipt["selection"], "takeover")
        self.assertLess(receipt["previous_holder_idle_seconds"], 5)
        self.assertEqual(self.inbox(self.new, key=replacement)["messages"], [])
        with self.assertRaises(WireError):
            self.lease(self.old, False)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM remote_attachments").fetchone(), (1,))

    def test_heartbeat_delays_expiry_and_a_fresh_attachment_can_rejoin_after_clean_exit(self):
        with patch("time.time", return_value=2000):
            self.join(self.old)
        with patch("time.time", return_value=2550):
            self.lease(self.old, True)
        key = "m1-" + "B" * 26
        with patch("time.time", return_value=3000), self.assertRaises(WireError):
            self.join(self.new, key=key)
        with patch("time.time", return_value=3150):
            self.assertEqual(self.join(self.new, key=key)["previous_holder_idle_seconds"], 600)
        self.key = key
        self.lease(self.new, False)
        self.assertEqual(self.join("c" * 32)["selection"], "existing")

    def test_wait_rechecks_generation_and_readonly_channels_cannot_claim_a_stale_join(self):
        self.join(self.old)
        with self.assertRaises(WireError):
            netmail.wait_v1(b'{"agent":"builder-work","seconds":1}', key=self.key, attachment=self.old,
                            pause=lambda _: self.join(self.new), **self.auth)
        with self.assertRaises(WireError):
            netseats.channels_v1(b'{"role":"builder"}', key=self.key, attachment=self.old, **self.auth)
        listing = netseats.channels_v1(b'{"role":"builder"}', key=None, **self.auth)
        self.assertNotIn("joined", listing)
        self.assertEqual(netseats.channels_v1(b'{"role":"builder"}', key=self.key, attachment=self.new,
                                              **self.auth)["joined"], "builder-work")

    def test_pinned_client_renews_and_closes_its_attachment_on_a_loopback_hub(self):
        from http.client import HTTPSConnection
        from agent_huddle import clientconf, remote, tlspin
        from agent_huddle.server import PairingServer
        cert, secret = self.root / "cert.pem", self.root / "key.pem"
        der = tlspin.create(cert, secret)
        store = self.auth["store"]
        hub = PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=secret, store=store)
        self.addCleanup(hub.server_close)
        serving = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.01})
        serving.start()
        self.addCleanup(serving.join, 5)
        self.addCleanup(hub.shutdown)
        address = hub.server_address[:2]
        code = store.create_invite(name="pinned", project="demo", roles=["builder"], channels=["work"],
                                   default_channel="work", aliases={}, repo_ids=[], send_allowed=True,
                                   addresses=[pairing.format_address(*address)])
        paired = remote.pair_remote(pairing.join_line((address,), code, pairing.fingerprint(der)))
        home = self.root.parent / "joining-home"
        home.mkdir()
        hub_id = clientconf.save_pairing(paired, home=home)["hub_id"]
        with closing(HTTPSConnection(*address, context=tlspin.pinned_context(der), timeout=5)) as conn:
            conn.connect()
            tlspin.check_pin(conn.sock, der)
            conn.request("POST", "/v1/join", json.dumps({"role": "builder", "key": self.key}), headers={
                "Authorization": "Bearer " + paired.reply["credential"], "X-Huddle-Protocol": "1",
                "Content-Type": "application/json", "X-Huddle-Attachment": self.old})
            with closing(conn.getresponse()) as reply:
                self.assertEqual(reply.status, 200)
                self.assertEqual(json.loads(reply.read())["identity"], "builder-work")
        options = dict(key=self.key, attachment=self.old, agent="builder-work", home=home, expected_project="demo")
        for active in (True, False):
            self.assertEqual(netlease.remote_lease(hub_id, active=active, **options),
                             {"project": "demo", "identity": "builder-work", "active": active})
        with self.assertRaisesRegex(ValueError, "HTTP 403"):
            netlease.remote_lease(hub_id, active=True, **options)
