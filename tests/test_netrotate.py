"""Owner certificate rotation on a disposable stopped hub."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle import cli, netcli, netrotate, pairing, tlspin
from agent_huddle.cli import Mailbox, create_configuration
from agent_huddle.grants import PairingStore
from agent_huddle.leases import Lease
from agent_huddle.netapi import WireError


class RotationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.hub = self.root / "hub"
        self.hub.mkdir(mode=0o700)
        self.der = tlspin.create(self.hub / "cert.pem", self.hub / "key.pem")
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        create_configuration(self.root, "demo", ["builder", "reader"])
        Mailbox(self.root, {"demo": {"builder"}}).close()
        self.invite = dict(name="laptop", project="demo", roles=["builder"], aliases={}, channels=None,
                           default_channel=None, send_allowed=True, repo_ids=[], addresses=["127.0.0.1:8770"])
        nonce, fp = pairing.new_nonce(), pairing.fingerprint(self.der)
        code = self.store.create_invite(**self.invite)
        self.machine = self.store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                                         proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))
        self.pending = self.store.create_invite(**self.invite)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO seats VALUES('demo','builder-local','holder',10)")
            db.execute("INSERT INTO messages VALUES('demo','kept','builder','builder',NULL,'saved history',"
                       "0,10,'completed',5,'note')")

    def test_preview_writes_nothing_and_live_hub_refuses_apply(self):
        names = list(self.hub.iterdir())
        previous = [p.read_bytes() for p in [*names, self.store.path]]
        plan = netrotate.rotate_certificate(self.root, yes=False)
        self.assertEqual((plan["applied"], plan["machines"], plan["invites"]), (False, 1, 1))
        self.assertEqual(set(self.hub.iterdir()), set(names))
        self.assertEqual([p.read_bytes() for p in [*names, self.store.path]], previous)
        with closing(Lease.try_acquire(self.hub / "serve.lock")):
            with self.assertRaisesRegex(ValueError, "stop"):
                netrotate.rotate_certificate(self.root, yes=True)
        self.assertEqual(self.store.authenticate(self.machine["credential"], peer_ip="127.0.0.1")["project"], "demo")
        self.assertEqual(tlspin.load_certificate(self.hub / "cert.pem"), self.der)

    def test_applied_rotation_rekeys_the_hub_invalidates_credentials_and_preserves_local_mail(self):
        receipt = netrotate.rotate_certificate(self.root, yes=True)
        self.assertTrue(receipt["applied"])
        current = netcli._identity(self.hub, create=False)
        self.assertNotEqual(current, pairing.fingerprint(self.der))
        self.assertEqual(receipt["short_key"], pairing.short_key(current))
        tlspin.server_context(self.hub / "cert.pem", self.hub / "key.pem")
        with self.assertRaises(WireError) as denied:
            self.store.authenticate(self.machine["credential"], peer_ip="127.0.0.1")
        self.assertEqual(denied.exception.status, 401)
        nonce = pairing.new_nonce()
        with self.assertRaises(WireError) as denied:
            self.store.redeem(peer_ip="127.0.0.1", fingerprint=current, nonce=nonce,
                              proof=pairing.client_proof(pairing.invite_key(self.pending), current, nonce))
        self.assertEqual(denied.exception.status, 401)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT session FROM seats").fetchall(), [("holder",)])
            self.assertEqual(db.execute("SELECT body FROM messages").fetchall(), [("saved history",)])

    def test_interrupted_publication_prevents_serving_or_inviting_until_explicit_resume(self):
        real_replace = os.replace
        def interrupt(source, target):
            if Path(target).name == "cert.pem":
                raise OSError("interrupted")
            real_replace(source, target)
        with patch("agent_huddle.netrotate.os.replace", side_effect=interrupt), \
                self.assertRaisesRegex(ValueError, "serve --rotate-cert --yes"):
            netrotate.rotate_certificate(self.root, yes=True)
        with self.assertRaisesRegex(ValueError, "rotation"):
            netcli._identity(self.hub, create=False)
        with self.assertRaises(WireError):
            self.store.authenticate(self.machine["credential"], peer_ip="127.0.0.1")
        self.assertTrue(netrotate.rotate_certificate(self.root, yes=True)["applied"])
        self.assertNotEqual(netcli._identity(self.hub, create=False), pairing.fingerprint(self.der))
        self.assertEqual(set(p.name for p in self.hub.iterdir()), {"cert.pem", "key.pem", "serve.lock"})

    def test_restored_old_identity_cannot_reopen_the_hub_and_rotation_can_repair_it(self):
        first_cert = (self.hub / "cert.pem").read_bytes()
        first_key = (self.hub / "key.pem").read_bytes()
        netrotate.rotate_certificate(self.root, yes=True)
        (self.hub / "cert.pem").write_bytes(first_cert)
        (self.hub / "key.pem").write_bytes(first_key)
        with self.assertRaisesRegex(ValueError, "stored hub fingerprint"):
            netcli._identity(self.hub, create=False)
        receipt = netrotate.rotate_certificate(self.root, yes=True)
        self.assertEqual(receipt["short_key"], pairing.short_key(netcli._identity(self.hub, create=False)))
        self.assertNotEqual(tlspin.load_certificate(self.hub / "cert.pem"), self.der)

    def test_public_command_previews_and_requires_explicit_apply(self):
        def call(*options):
            args = ["agent-huddle", "--root", str(self.root), "serve", *options]
            with patch("sys.argv", args), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                status = cli.entrypoint()
            return status, json.loads(out.getvalue() if status == 0 else err.getvalue())
        self.assertEqual(call("--rotate-cert")[1]["applied"], False)
        self.assertEqual(call("--rotate-cert", "--port", "9999")[0], 2)
        status, receipt = call("--rotate-cert", "--yes")
        self.assertEqual((status, receipt["applied"]), (0, True))
        self.assertNotIn(self.machine["credential"], str(receipt))
