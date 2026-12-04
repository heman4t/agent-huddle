"""Exercise grant-scoped remote state changes and cancellable waits over pinned loopback TLS."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing, ExitStack
from http.client import HTTPSConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_huddle import netmail, pairing, remote, tlspin
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.grants import PairingStore
from agent_huddle.server import PairingServer


class NetworkOperationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        create_configuration(self.root, "demo", ["builder", "reader", "operator"])
        Mailbox(self.root, load_configuration(self.root)).close()
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        self.der = tlspin.create(cert, key)
        self.hub = PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=key, store=self.store)
        self.addCleanup(self.hub.server_close)
        thread = threading.Thread(target=self.hub.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.hub.shutdown)
        self.key = "m1-" + "A" * 26
        self.writer = self.machine("builder", send=True)
        self.reader = self.machine("reader", send=False)

    def machine(self, role, *, send):
        code = self.store.create_invite(name=role, project="demo", roles=[role], channels=["spare", "work"],
                                        default_channel="work", aliases={}, repo_ids=[], send_allowed=send,
                                        addresses=["127.0.0.1:8770"])
        nonce, fp = pairing.new_nonce(), pairing.fingerprint(self.der)
        return self.store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                                 proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))

    def request(self, machine, operation, fields, key, *, attachment=None):
        conn = HTTPSConnection(*self.hub.server_address[:2], context=tlspin.pinned_context(self.der), timeout=5)
        conn.connect()
        tlspin.check_pin(conn.sock, self.der)
        headers = {"X-Huddle-Protocol": "1", "Content-Type": "application/json",
                   "Authorization": "Bearer " + machine["credential"]}
        if key is not None:
            headers["X-Huddle-Seat-Key"] = key
        if attachment is not None:
            headers["X-Huddle-Attachment"] = attachment
        conn.request("POST", "/v1/" + operation, body=json.dumps(fields).encode(), headers=headers)
        return conn

    def post(self, machine, op, fields, expected=200, *, keyed=True):
        with closing(self.request(machine, op, fields, self.key if keyed else None)) as conn:
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, (op, result))
            return result

    def join(self, machine, role):
        return self.post(machine, "join", {"role": role, "key": self.key})

    def send(self, ident):
        return self.post(self.writer, "send", {"sender": "builder-work", "recipient": "reader-work",
                                               "id": ident, "body": "private fixture"})

    def test_roster_pages_and_capabilities_expose_only_scoped_public_facts(self):
        self.join(self.writer, "builder")
        self.join(self.reader, "reader")
        self.send("listed")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO seats VALUES(?,?,?,?)", ("demo", "operator-work", "fixture-local", 12))
            db.execute("INSERT INTO seats VALUES(?,?,?,?)", ("demo", "operator-outside", "fixture-hidden", 12))
        rows = []
        for offset in (0, 2, 4):
            page = self.post(self.reader, "roster", {"limit": 2, "offset": offset}, keyed=False)
            self.assertEqual((page["project"], len(page["seats"]), page["has_more"]), ("demo", 2, offset < 4))
            rows.extend(page["seats"])
        seats = {r["identity"]: r for r in rows}
        self.assertEqual(len(seats), 6)
        self.assertNotIn("operator-outside", seats)
        self.assertEqual(seats["reader-work"].keys(),
                         {"agent", "channel", "identity", "held", "held_by_you", "open", "last_activity", "machine_name"})
        self.assertEqual((seats["reader-work"]["machine_name"], seats["reader-work"]["held_by_you"],
                          seats["reader-work"]["open"]), ("reader", True, 1))
        self.assertEqual((seats["builder-work"]["machine_name"], seats["builder-work"]["held_by_you"]), ("builder", False))
        self.assertTrue(seats["operator-work"]["held"])
        self.assertIsNone(seats["operator-work"]["machine_name"])
        self.assertFalse(seats["reader-spare"]["held"])
        self.assertIsNone(seats["reader-spare"]["last_activity"])
        self.post(self.reader, "roster", {"limit": True}, 400)
        caps = self.post(self.reader, "capabilities", {}, keyed=False)
        self.assertIn("roster", caps["network_operations"])
        self.assertEqual(caps["seat_ownership_by_transport"]["huddle-https"], "machine-bound")
        self.assertFalse(caps["send_allowed"])
        self.assertTrue(self.post(self.writer, "capabilities", {}, keyed=False)["send_allowed"])
        self.store.revoke(self.reader["machine_id"], project="demo")
        for operation in ("roster", "capabilities"):
            self.post(self.reader, operation, {}, 401, keyed=False)

    def test_channels_before_join_are_grant_scoped_and_keyed_info_does_not_renew(self):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO seats VALUES('demo','reader-hidden','private-local-session',10)")
        info = self.post(self.reader, "channels", {"role": "reader"}, keyed=False)
        self.assertEqual(info, {"project": "demo", "role": "reader", "roles": ["builder", "operator", "reader"],
                                "default_channel": "work", "channels": [{"channel": "spare", "held": False},
                                                                        {"channel": "work", "held": False}]})
        self.assertIsNone(self.post(self.reader, "channels", {"role": "reader"})["joined"])
        self.post(self.reader, "channels", {"role": "builder"}, 403)
        self.join(self.reader, "reader")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE remote_seats SET renewed_at=15")
        info = self.post(self.reader, "channels", {"role": "reader"})
        self.assertEqual(info["joined"], "reader-work")
        self.assertEqual(info["channels"][1], {"channel": "work", "held": True})
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT renewed_at FROM remote_seats").fetchone(), (15,))

    def test_ack_withdraw_and_leave_require_the_right_grant_and_seat(self):
        self.join(self.writer, "builder")
        self.join(self.reader, "reader")
        self.send("a")
        fields = {"agent": "reader-work", "id": "a", "state": "received"}
        self.post(self.reader, "ack", fields, 403, keyed=False)
        self.post(self.writer, "ack", fields, 403)
        self.post(self.reader, "ack", {**fields, "state": "invalid"}, 400)
        for _ in range(2):
            self.assertEqual(self.post(self.reader, "ack", fields), {"message_id": "a", "state": "received"})
        self.post(self.reader, "withdraw", {"agent": "reader-work", "id": "a"}, 403)
        self.assertEqual(self.post(self.writer, "withdraw", {"agent": "builder-work", "id": "a"}),
                         {"message_id": "a", "state": "withdrawn"})
        for ident in ("a", "unknown"):
            self.assertEqual(self.post(self.writer, "ack", {"agent": "builder-work", "id": ident,
                                                            "state": "received"}, 404), {"error": "message unavailable"})
        self.assertEqual(self.post(self.reader, "leave", {"agent": "reader-work"}),
                         {"project": "demo", "identity": "reader-work", "channel": "work", "status": "left"})
        self.post(self.reader, "inbox", {"agent": "reader-work"}, 403)
        self.assertIsNone(self.post(self.reader, "channels", {"role": "reader"})["joined"])

    def test_wake_request_returns_only_the_next_addressed_root_request_after_the_checkpoint(self):
        self.join(self.writer, "builder")
        self.join(self.reader, "reader")
        for i in range(22):
            self.send(f"note-{i}")
        for name in ("request-reply", "expired", "settled", "first", "second"):
            self.send(name)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET kind='request' WHERE message_id NOT LIKE 'note-%'")
            db.execute("UPDATE messages SET reply_to='note-0' WHERE message_id='request-reply'")
            db.execute("UPDATE messages SET expires_at=1 WHERE message_id='expired'")
            db.execute("UPDATE messages SET state='received' WHERE message_id='settled'")
        fields = {"agent": "reader-work", "after": None, "seconds": 0}
        self.assertEqual(self.post(self.reader, "wake-request", fields), {"message_id": "first"})
        fields["after"] = "first"
        self.assertEqual(self.post(self.reader, "wake-request", fields), {"message_id": "second"})
        self.post(self.reader, "wake-request", {**fields, "agent": "builder-work"}, 403)
        self.post(self.reader, "wake-request", {**fields, "after": 3}, 400)
        fields["after"] = "second"
        self.assertEqual(self.post(self.reader, "wake-request", fields), {"message_id": None})

    def test_request_subscription_wakes_on_a_new_root_request_and_revocation(self):
        self.join(self.writer, "builder")
        self.join(self.reader, "reader")
        fields = {"agent": "reader-work", "after": None, "seconds": 4}
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(self.post, self.reader, "wake-request", fields)
            self.send("ignored-handoff")
            with self.assertRaises(FutureTimeout):
                pending.result(timeout=0.15)
            self.post(self.writer, "send", {"sender": "builder-work", "recipient": "reader-work",
                                            "id": "work", "kind": "request", "body": "sample"})
            self.assertEqual(pending.result(timeout=2), {"message_id": "work"})
            revoked = pool.submit(self.post, self.reader, "wake-request", {**fields, "after": "work"}, 401)
            with self.assertRaises(FutureTimeout):
                revoked.result(timeout=0.1)
            self.store.revoke(self.reader["machine_id"], project="demo")
            revoked.result(timeout=2)

    def test_stopping_a_request_listener_interrupts_both_workers_and_a_stopped_listener_cannot_reconnect(self):
        self.join(self.reader, "reader")
        host, port = self.hub.server_address
        saved = SimpleNamespace(record={**self.reader, "addresses": [f"{host}:{port}"]}, peer_der=self.der)
        cancel = remote.WakeConnection()
        args = dict(key=self.key, agent="reader-work", after=None, seconds=45, cancel=cancel)
        with patch("agent_huddle.clientconf.load_saved_pairing", return_value=saved), ThreadPoolExecutor() as pool:
            pending = pool.submit(remote.remote_wake_request, "test", **args)
            try:
                self.eventually(lambda: self.hub.limits._by_credential)
            finally:
                cancel.stop()
            with self.assertRaises(ConnectionError):
                pending.result(timeout=2)
            self.eventually(lambda: not self.hub.limits._by_credential)
            with self.assertRaises(ConnectionError), patch.object(remote, "HTTPSConnection", side_effect=AssertionError):
                remote.remote_wake_request("test", **args)

    def test_idle_request_wait_rechecks_only_on_changes_and_rejects_an_attachment_replaced_during_the_wait(self):
        args = {"role": "reader", "key": self.key}
        old, new = "a" * 32, "b" * 32
        with closing(self.request(self.reader, "join", args, self.key, attachment=old)) as conn:
            self.assertEqual(conn.getresponse().status, 200)
        fields = {"agent": "reader-work", "after": None, "seconds": 45}
        with patch.object(netmail, "next_request", wraps=netmail.next_request) as scans:
            with closing(self.request(self.reader, "wake-request", fields, self.key, attachment=old)) as waiter:
                self.eventually(lambda: scans.call_count >= 2)
                initial = scans.call_count
                time.sleep(0.12)
                self.assertLessEqual(scans.call_count, initial + 1)
                with closing(self.request(self.reader, "join", args, self.key, attachment=new)) as conn:
                    self.assertEqual(conn.getresponse().status, 200)
                waiter.sock.settimeout(2)
                self.assertEqual(waiter.getresponse().status, 403)

    def test_passive_request_waits_leave_capacity_for_foreground_mail_on_the_same_machine(self):
        self.join(self.reader, "reader")
        fields = {"agent": "reader-work", "after": None, "seconds": 45}
        with ExitStack() as pool:
            for _ in range(12):
                pool.enter_context(closing(self.request(self.reader, "wake-request", fields, self.key)))
            self.eventually(lambda: sum(self.hub.limits._by_credential.values()) == 12)
            with closing(self.request(self.reader, "wake-request", fields, self.key)) as excess:
                excess.sock.settimeout(2)
                self.assertEqual(excess.getresponse().status, 429)
            self.assertIn("network_operations", self.post(self.reader, "capabilities", {}, keyed=False))
        self.eventually(lambda: not self.hub.limits._by_credential)

    def test_wait_wakes_on_local_commit_and_returns_only_live_queued_mail(self):
        self.join(self.writer, "builder")
        self.join(self.reader, "reader")
        self.send("old")
        self.post(self.reader, "ack", {"agent": "reader-work", "id": "old", "state": "received"})
        self.send("expired")
        mailbox = self.root / "mailbox.sqlite3"
        with closing(sqlite3.connect(mailbox)) as db, db:
            db.execute("UPDATE messages SET expires_at=1 WHERE message_id='expired'")
        fields = {"agent": "reader-work", "seconds": 0.02}
        self.assertEqual(self.post(self.reader, "wait", fields), {"messages": [], "has_more": False, "timed_out": True})
        with closing(sqlite3.connect(mailbox)) as db, db:
            db.execute("UPDATE remote_seats SET renewed_at=0 WHERE identity='reader-work'")
        with closing(self.request(self.reader, "wait", {**fields, "seconds": 30}, self.key)) as conn:
            with closing(sqlite3.connect(mailbox, timeout=0.5)) as db, db:
                self.eventually(lambda: db.execute(
                    "SELECT renewed_at FROM remote_seats WHERE identity='reader-work'").fetchone()[0] > 0)
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO messages VALUES('demo','local','operator-work','reader-work',NULL,"
                           "'private',0,?,'queued',0,'note')", (time.time() + 60,))
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            reply = json.loads(response.read())
            self.assertEqual([(row["message_id"], row["from_machine"]) for row in reply["messages"]], [("local", None)])
            self.assertFalse(reply["has_more"] or reply["timed_out"])
            self.assertNotIn("private", json.dumps(reply))
        self.send("new")
        rows = self.post(self.reader, "wait", fields)["messages"]
        self.assertEqual(rows[-1]["from_machine"], self.writer["machine_id"])
        for seconds in (0, -1, 46, True, "1"):
            self.post(self.reader, "wait", {**fields, "seconds": seconds}, 400)
        self.post(self.writer, "wait", fields, 403)
        with closing(sqlite3.connect(mailbox)) as db, db:
            db.executemany("INSERT INTO messages VALUES('demo',?,'operator-work','reader-work',NULL,"
                           "'private',2,?,'queued',2,'note')",
                           [(f"extra-{n:02}", time.time() + 60) for n in range(20)])
        page = self.post(self.reader, "wait", fields)
        self.assertEqual((len(page["messages"]), page["has_more"]), (20, True))

    def test_withdraw_cannot_retract_a_previous_machines_message_on_the_same_seat(self):
        self.join(self.writer, "builder")
        self.send("before")
        self.store.revoke(self.writer["machine_id"], project="demo")
        replacement = self.machine("builder", send=True)
        self.join(replacement, "builder")
        for ident in ("before", "missing"):
            self.assertEqual(self.post(replacement, "withdraw", {"agent": "builder-work", "id": ident}, 404),
                             {"error": "message unavailable"})

    def test_idle_wait_releases_its_worker_on_disconnect_and_on_external_revoke(self):
        self.join(self.reader, "reader")
        fields = {"agent": "reader-work", "seconds": 45}
        with closing(self.request(self.reader, "wait", fields, self.key)):
            self.eventually(lambda: self.hub.limits._by_credential)
        self.eventually(lambda: not self.hub.limits._by_credential)
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.reader, "wait", fields, 401)
            self.eventually(lambda: self.hub.limits._by_credential)
            PairingStore(self.store.path).revoke(self.reader["machine_id"], project="demo")
            self.assertEqual(pending.result(timeout=2), {"error": "machine authentication refused"})

    def eventually(self, condition):
        until = time.monotonic() + 2
        while not condition() and time.monotonic() < until:
            time.sleep(0.005)
        self.assertTrue(condition())
