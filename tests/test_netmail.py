"""Check remote messaging authorization and provenance against the same mailbox as local callers."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle import netmail, pairing
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import WireError
from agent_huddle.netseats import join_v1


class RemoteMailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "mail"
        create_configuration(self.root, "demo", ["builder", "reader"])
        with closing(Mailbox(self.root, load_configuration(self.root))):
            pass
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        self.key = "m1-" + "A" * 26
        self.writer = self.join("builder")
        self.reader = self.join("reader")

    def join(self, role):
        code = self.store.create_invite(name=role, project="demo", roles=[role], channels=["work"], aliases={},
                                        default_channel="work", repo_ids=[], send_allowed=True, addresses=["127.0.0.1:8770"])
        nonce, fp = pairing.new_nonce(), bytes(32)
        machine = self.store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                                    proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))
        join_v1(json.dumps({"role": role, "key": self.key}).encode(), store=self.store,
                credential=machine["credential"], peer_ip="127.0.0.1")
        return machine

    def call(self, op, machine, **fields):
        return netmail.mail_v1(op, json.dumps(fields).encode(), key=self.key, credential=machine["credential"],
                               peer_ip="127.0.0.1", store=self.store)

    def test_unknown_and_another_recipients_message_get_the_same_refusal(self):
        sent = dict(sender="builder-work", recipient="reader-work", id="first", body="hello")
        self.call("send", self.writer, **sent)
        for ident in ("absent", "first"):
            with self.subTest(ident=ident), self.assertRaises(WireError) as error:
                self.call("show", self.writer, agent="builder-work", id=ident)
            self.assertEqual((error.exception.status, str(error.exception)), (404, "message unavailable"))
        shown = self.call("show", self.reader, agent="reader-work", id="first")
        self.assertEqual((shown["from_machine"], shown["body"]), (self.writer["machine_id"], "hello"))

    def test_replacement_holder_cannot_claim_an_earlier_machines_send(self):
        sent = dict(sender="builder-work", recipient="reader-work", id="stable", body="hello")
        self.call("send", self.writer, **sent)
        self.store.revoke(self.writer["machine_id"], project="demo")
        replacement = self.join("builder")
        with self.assertRaises(WireError) as error:
            self.call("send", replacement, **sent)
        self.assertEqual(error.exception.status, 403)
        reply = self.call("inbox", self.reader, agent="reader-work")
        self.assertEqual(reply["messages"][0]["from_machine"], self.writer["machine_id"])

    def test_a_lost_audit_acknowledgement_is_safe_to_retry_with_the_same_id(self):
        sent = dict(sender="builder-work", recipient="reader-work", id="retry", body="one message")
        with patch.object(netmail.netaudit, "flush_audit", side_effect=WireError(503, "busy")), self.assertRaises(WireError):
            self.call("send", self.writer, **sent)
        receipt = self.call("send", self.writer, **sent)
        self.assertEqual(receipt["message_id"], "retry")
        with closing(sqlite3.connect(self.root / "network.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM send_audit").fetchone(), (1,))
        inbox = self.call("inbox", self.reader, agent="reader-work")
        self.assertEqual([row["message_id"] for row in inbox["messages"]], ["retry"])
