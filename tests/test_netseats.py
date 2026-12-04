"""Machine-bound seat selection and ownership inside a disposable hub transaction."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle import netseats, pairing
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import WireError


class RemoteSeatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "hub"
        create_configuration(self.root, "demo", ["builder", "reader"])
        with closing(Mailbox(self.root, load_configuration(self.root))):
            pass
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        self.first = self.machine()
        self.key = "m1-" + "A" * 26
        clock = patch.object(netseats, "time", autospec=True)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.time.return_value = 1000

    def machine(self, **extra):
        grant = dict(name="laptop", project="demo", roles=["builder"], channels=["work", "spare"],
                     aliases={}, default_channel="work", repo_ids=[], send_allowed=False, addresses=["127.0.0.1:8770"])
        code = self.store.create_invite(**{**grant, **extra})
        fp, nonce = bytes(32), pairing.new_nonce()
        return self.store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                                 proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))

    def join(self, machine=None, **changes):
        fields = {"role": "builder", "key": self.key, **changes}
        return netseats.join_v1(json.dumps(fields).encode(), credential=(machine or self.first)["credential"],
                                peer_ip="127.0.0.1", store=self.store)

    def test_selects_routes_reuses_same_seat_and_rejects_switches(self):
        result = self.join(routes=["spare"])
        self.assertEqual(result, {"status": "joined", "selection": "route", "agent": "builder", "channel": "spare",
                                  "identity": "builder-spare", "project": "demo"})
        self.assertEqual(self.join()["selection"], "existing")
        with self.assertRaises(WireError) as error:
            self.join(channel="work")
        self.assertEqual(error.exception.status, 409)
        self.assertNotIn(self.key, str(error.exception))
        self.assertNotIn(self.first["credential"], str(error.exception))

    def test_waiting_seat_and_explicit_default_order(self):
        self.assertEqual(self.join()["selection"], "default")
        second = self.machine(roles=["reader"], default_channel=None)
        self.assertEqual(self.join(second, role="reader")["selection"], "waiting")
        self.assertEqual(self.join(self.machine(), channel="spare")["selection"], "explicit")

    def test_lease_transfer_only_after_deadline_for_the_same_machine_and_role(self):
        self.join()
        new_key = "m1-" + "B" * 26
        self.clock.time.return_value = 1599
        with self.assertRaises(WireError) as error:
            self.join(key=new_key)
        self.assertEqual(error.exception.status, 409)
        self.clock.time.return_value = 1600
        other = self.machine()
        with self.assertRaises(WireError) as error:
            self.join(other, key=new_key)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.join(key=new_key), {"status": "joined", "selection": "takeover", "project": "demo",
                         "agent": "builder", "identity": "builder-work", "channel": "work",
                         "previous_holder_idle_seconds": 600})
        with self.assertRaises(WireError):
            self.join()

    def test_local_holder_even_with_matching_session_needs_a_matching_remote_ledger(self):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO seats VALUES(?,?,?,?)",
                       ("demo", "builder-work", "r." + self.first["machine_id"] + "." + self.key, 10))
        with self.assertRaises(WireError) as error:
            self.join()
        self.assertEqual(error.exception.status, 409)
        self.store.revoke(self.first["machine_id"], project="demo")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT identity FROM seats").fetchall(), [("builder-work",)])

    def test_expired_grant_no_longer_reserves_a_seat_against_an_authorized_join(self):
        with patch("agent_huddle.grants.time.time", return_value=1000):
            temporary = self.machine(grant_expires_at=1010)
            self.join(temporary)
        with patch("agent_huddle.grants.time.time", return_value=1009), self.assertRaises(WireError) as active:
            self.join(self.first)
        self.assertEqual(active.exception.status, 409)
        with patch("agent_huddle.grants.time.time", return_value=1010):
            with self.assertRaises(WireError) as expired:
                self.join(temporary)
            self.assertEqual(expired.exception.status, 401)
            self.assertEqual(self.join(self.first)["status"], "joined")

    def test_retry_extends_the_lease_and_a_failed_lease_write_rolls_back_the_seat(self):
        self.join()
        self.clock.time.return_value += 599
        self.assertEqual(self.join()["status"], "already_joined")
        self.clock.time.return_value += 2
        with self.assertRaises(WireError) as busy:
            self.join(key="m1-" + "B" * 26)
        self.assertEqual(busy.exception.status, 409)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            db.execute("CREATE TRIGGER refuse_lease BEFORE INSERT ON remote_seats "
                       "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaises(WireError) as failure:
            self.join(key="m1-" + "B" * 26, channel="spare")
        self.assertEqual(failure.exception.status, 500)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT identity FROM seats").fetchall(), [("builder-work",)])

    def test_roster_edit_cannot_transfer_a_lease_to_a_different_role_with_the_same_spelling(self):
        paired = self.machine(roles=["builder", "builder-web"], channels=None)
        self.join(paired, channel="web-dev")
        (self.root / "config.json").write_text(json.dumps({"version": 1, "projects": {"demo": ["builder-web", "reader"]}}))
        self.clock.time.return_value += 900
        with self.assertRaises(WireError) as error:
            self.join(paired, role="builder-web", channel="dev", key="m1-" + "B" * 26)
        self.assertEqual(error.exception.status, 409)

    def test_bad_fields_and_unauthorized_routes_do_not_take_seats(self):
        cases = [({"channel": None}, 400), ({"key": "raw-secret"}, 400), ({"routes": ["work", "work"]}, 400),
                 ({"routes": ["../work"]}, 400), ({"paths": []}, 400), ({"role": "reader"}, 403),
                 ({"routes": ["forbidden"]}, 403), ({"channel": "other"}, 403), ({"routes": ["work", "spare"]}, 409)]
        for fields, status in cases:
            with self.subTest(fields=fields), self.assertRaises(WireError) as error:
                self.join(**fields)
            self.assertEqual(error.exception.status, status)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM seats").fetchone(), (0,))
