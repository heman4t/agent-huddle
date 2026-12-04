"""Two independently paired machines exchange mail over pinned TLS on a disposable loopback hub."""
from contextlib import closing
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from agent_huddle import pairing, tlspin
from agent_huddle.clientconf import load_saved_pairing, save_pairing
from agent_huddle.grants import PairingStore
from agent_huddle.remote import (pair_remote, remote_ack, remote_inbox, remote_join, remote_leave, remote_send,
                                 remote_show)
from agent_huddle.server import PairingServer


class RemoteMailHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.owner = self.top / "owner"
        self.owner.mkdir(mode=0o700)
        self.root = self.owner / "mailbox"
        self.local("init", "--project", "demo", "--agents", "builder", "reviewer", "operator")
        self.store = PairingStore(self.root / "network.sqlite3")
        self.store.initialize()
        cert, key = self.owner / "cert.pem", self.owner / "key.pem"
        self.pin = pairing.fingerprint(tlspin.create(cert, key))
        hub = PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=key, store=self.store)
        self.addCleanup(hub.server_close)
        self.address = hub.server_address[:2]
        thread = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(hub.shutdown)
        # Even the same chat key on both machines must resolve to two separate seats.
        self.key = "m1-" + "B" * 26

    def local(self, *args):
        env = dict(os.environ, HOME=str(self.owner), USERPROFILE=str(self.owner),
                   LOCALAPPDATA=str(self.owner / "local"), XDG_CONFIG_HOME=str(self.owner / "config"),
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        run = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root), *args],
                             env=env, cwd=self.owner, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def machine(self, role, *, send_allowed=True, attachment=None):
        home = self.top / role
        home.mkdir(mode=0o700)
        code = self.store.create_invite(name=role, project="demo", roles=["builder", "reviewer"], channels=["work"],
                                        aliases={}, default_channel="work", repo_ids=[], send_allowed=send_allowed,
                                        addresses=[pairing.format_address(*self.address)])
        line = pairing.join_line((self.address,), code, self.pin)
        receipt = save_pairing(pair_remote(line), home=home)
        machine = load_saved_pairing(receipt["hub_id"], home=home)
        joined = remote_join(receipt["hub_id"], home=home, expected_project="demo", role=role, key=self.key,
                             channel="work", attachment=attachment)
        self.assertEqual(joined["identity"], role + "-work")
        return machine

    def post(self, machine, op, body, expected=200, *, include_key=True, attachment=None):
        ctx = tlspin.pinned_context(machine.peer_der)
        with closing(HTTPSConnection(*self.address, context=ctx, timeout=10)) as conn:
            conn.auto_open = 0
            conn.connect()
            tlspin.check_pin(conn.sock, machine.peer_der)
            headers = {"Content-Type": "application/json", "X-Huddle-Protocol": "1",
                       "Authorization": "Bearer " + machine.record["credential"]}
            if op != "join" and include_key:
                headers["X-Huddle-Seat-Key"] = self.key
            if attachment is not None:
                headers["X-Huddle-Attachment"] = attachment
            conn.request("POST", "/v1/" + op, body=json.dumps(body).encode(), headers=headers)
            with closing(conn.getresponse()) as response:
                self.assertEqual(response.status, expected, op)
                return json.loads(response.read())

    def test_independent_seats_exchange_a_nonce_and_preserve_retry_and_provenance(self):
        builder = self.machine("builder")
        reviewer = self.machine("reviewer")
        self.assertNotEqual(builder.record["machine_id"], reviewer.record["machine_id"])
        nonce = secrets.token_hex(12)
        send = {"sender": "builder-work", "recipient": "reviewer-work", "id": "first-remote",
                "body": nonce, "kind": "request", "ttl": 900}
        sent = self.post(builder, "send", send)
        self.assertEqual((sent["message_id"], sent["recipient_seat"]), ("first-remote", "held"))
        self.assertEqual(self.post(builder, "send", send), sent)
        self.local("join", "--project", "demo", "--agent", "operator", "--channel", "work", "--session", "local-chat")
        self.local("send", "--project", "demo", "--sender", "operator-work", "--recipient", "reviewer-work",
                   "--session", "local-chat", "--id", "later-local", "--body", "from the local CLI")

        read_as = {"agent": "reviewer-work"}
        for offset, ident, origin, more in ((0, "first-remote", builder.record["machine_id"], True),
                                            (1, "later-local", None, False)):
            page = self.post(reviewer, "inbox", {**read_as, "limit": 1, "offset": offset})
            self.assertEqual((len(page["messages"]), page["has_more"]), (1, more))
            row = page["messages"][0]
            self.assertEqual((row["message_id"], row["from_machine"]), (ident, origin))
            self.assertNotIn("body", row)
        original = self.post(reviewer, "show", {**read_as, "id": "first-remote"})
        self.assertEqual((original["body"], original["from_machine"]), (nonce, builder.record["machine_id"]))
        local = self.post(reviewer, "show", {**read_as, "id": "later-local"})
        self.assertEqual((local["body"], local["from_machine"]), ("from the local CLI", None))

        self.post(builder, "inbox", read_as, expected=403)
        self.post(builder, "show", {**read_as, "id": "first-remote"}, expected=403)
        reply = {"sender": "reviewer-work", "recipient": "builder-work", "reply_to": "first-remote",
                 "body": "received " + original["body"], "id": "answer"}
        self.post(builder, "send", reply, expected=403)
        self.post(reviewer, "send", reply)
        inbox = self.post(builder, "inbox", {"agent": "builder-work"})
        self.assertEqual([row["message_id"] for row in inbox["messages"]], ["answer"])
        answer = self.post(builder, "show", {"agent": "builder-work", "id": "answer"})
        self.assertEqual((answer["body"], answer["reply_to"], answer["from_machine"]),
                         ("received " + nonce, "first-remote", reviewer.record["machine_id"]))

    def test_paired_clients_exchange_and_complete_a_request(self):
        builder = self.machine("builder").record
        reviewer = self.machine("reviewer").record
        self.assertNotEqual(builder["machine_id"], reviewer["machine_id"])
        hub = builder["hub_id"]
        self.assertEqual(hub, reviewer["hub_id"])
        first = dict(key=self.key, home=self.top / "builder", expected_project="demo")
        second = dict(key=self.key, home=self.top / "reviewer", expected_project="demo")
        nonce = secrets.token_hex(12)
        request = dict(sender="builder-work", recipient="reviewer-work", message_id="question", body=nonce, kind="request")
        sent = remote_send(hub, **first, **request)
        self.assertEqual(remote_send(hub, **first, **request), sent)
        page = remote_inbox(hub, **second, agent="reviewer-work", limit=1)
        self.assertFalse(page["has_more"])
        self.assertEqual([m["message_id"] for m in page["messages"]], ["question"])
        question = remote_show(hub, **second, agent="reviewer-work", message_id="question")
        self.assertEqual((question["body"], question["from_machine"]), (nonce, builder["machine_id"]))
        remote_send(hub, **second, sender="reviewer-work", recipient="builder-work", message_id="answer",
                    body="received " + question["body"], reply_to="question", complete=True)
        self.assertEqual(remote_inbox(hub, **second, agent="reviewer-work")["messages"], [])
        self.assertEqual(remote_show(hub, **second, agent="reviewer-work", message_id="question")["state"], "completed")
        answers = remote_inbox(hub, **first, agent="builder-work")["messages"]
        self.assertEqual([m["message_id"] for m in answers], ["answer"])
        answer = remote_show(hub, **first, agent="builder-work", message_id="answer")
        self.assertEqual((answer["body"], answer["from_machine"], answer["reply_to"]),
                         ("received " + nonce, reviewer["machine_id"], "question"))
        receipt = {"message_id": "answer", "state": "received"}
        self.assertEqual(remote_ack(hub, **first, agent="builder-work", message_id="answer", state="received"), receipt)
        self.assertEqual(remote_ack(hub, **first, agent="builder-work", message_id="answer", state="received"), receipt)
        with self.assertRaisesRegex(ValueError, "404"):
            remote_ack(hub, **second, agent="reviewer-work", message_id="answer", state="received")
        self.store.revoke(reviewer["machine_id"], project="demo")
        with self.assertRaisesRegex(ValueError, "401"):
            remote_inbox(hub, **second, agent="reviewer-work")
        with self.assertRaisesRegex(ValueError, "401"):
            remote_ack(hub, **second, agent="reviewer-work", message_id="question", state="failed")

    def test_a_remote_chat_leaves_only_its_own_seat_and_its_mail_stays(self):
        builder = self.machine("builder")
        attachment = secrets.token_hex(16)
        reviewer = self.machine("reviewer", send_allowed=False, attachment=attachment)
        self.post(builder, "send", {"sender": "builder-work", "recipient": "reviewer-work", "id": "kept",
                                    "body": "still here"})
        mine = {"agent": "reviewer-work"}
        self.post(builder, "leave", mine, 403)  # no machine gives up another seat
        self.post(reviewer, "leave", mine, 403, include_key=False, attachment=attachment)
        self.post(reviewer, "leave", mine, 403)
        for body in ({}, {"agent": 7}, {**mine, "extra": 1}, ["reviewer-work"]):
            with self.subTest(body=body):
                self.post(reviewer, "leave", body, 400, attachment=attachment)

        def held(identity):
            return {row["identity"]: row["held"] for row in self.local("channels", "--project", "demo")}[identity]

        self.assertTrue(held("reviewer-work"))
        left = {"project": "demo", "identity": "reviewer-work", "channel": "work", "status": "left"}
        self.assertEqual(self.post(reviewer, "leave", mine, attachment=attachment), left)
        self.assertFalse(held("reviewer-work"))
        self.assertTrue(held("builder-work"))
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            leases = db.execute("SELECT identity FROM remote_seats WHERE project='demo'").fetchall()
            self.assertIsNone(db.execute("SELECT 1 FROM remote_attachments WHERE project='demo' "
                                         "AND identity='reviewer-work'").fetchone())
        self.assertEqual(leases, [("builder-work",)])
        for op, body in (("leave", mine), ("inbox", mine), ("show", {**mine, "id": "kept"})):
            with self.subTest(after=op):
                self.post(reviewer, op, body, 403, attachment=attachment)

        hub = reviewer.record["hub_id"]
        again = dict(home=self.top / "reviewer", expected_project="demo", key=self.key, attachment=secrets.token_hex(16))
        self.assertEqual(remote_join(hub, **again, role="reviewer", channel="work")["identity"], "reviewer-work")
        self.post(reviewer, "leave", mine, 403, attachment=attachment)
        self.assertEqual(remote_show(hub, **again, agent="reviewer-work", message_id="kept")["body"], "still here")
        self.assertEqual(remote_leave(hub, **again, agent="reviewer-work"), left)
        with self.assertRaisesRegex(ValueError, "403"):
            remote_leave(hub, **again, agent="reviewer-work")

    def test_a_remote_seat_acknowledges_only_its_own_mail(self):
        builder = self.machine("builder")
        reviewer = self.machine("reviewer")
        for ident, kind in (("note-1", "note"), ("ask-1", "request"), ("job-1", "handoff"), ("new-1", "handoff")):
            self.post(builder, "send", {"sender": "builder-work", "recipient": "reviewer-work", "id": ident,
                                        "body": "work " + ident, "kind": kind})
        mine = {"agent": "reviewer-work"}

        def ack(ident, state, expected=200):
            return self.post(reviewer, "ack", {**mine, "id": ident, "state": state}, expected)

        # A note closes in one step and a repeat is harmless; other kinds take every step, forward only.
        self.assertEqual(ack("note-1", "completed"), {"message_id": "note-1", "state": "completed"})
        self.assertEqual(ack("note-1", "completed"), {"message_id": "note-1", "state": "completed"})
        for state in ("received", "running", "completed"):
            self.assertEqual(ack("job-1", state), {"message_id": "job-1", "state": state})
        self.assertEqual(ack("job-1", "running", 400), {"error": "invalid transition completed -> running"})
        self.assertEqual(ack("ask-1", "received"), {"message_id": "ask-1", "state": "received"})
        self.assertIn("reply_to=ask-1", ack("ask-1", "completed", 400)["error"])  # a request needs its answer
        self.assertEqual([m["message_id"] for m in self.post(reviewer, "inbox", mine)["messages"]], ["ask-1", "new-1"])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            history = db.execute("SELECT message_id, state FROM acknowledgments WHERE project='demo' "
                                 "AND agent='reviewer-work' ORDER BY event_id").fetchall()
        self.assertEqual(history, [("note-1", "completed"), ("job-1", "received"), ("job-1", "running"),
                                   ("job-1", "completed"), ("ask-1", "received")])

        # Another seat's message and a missing one answer alike, and no machine acknowledges as another seat.
        unavailable = {"error": "message unavailable"}
        for ident in ("job-1", "no-such-message"):
            with self.subTest(ident=ident):
                self.assertEqual(self.post(builder, "ack", {"agent": "builder-work", "id": ident, "state": "failed"},
                                           404), unavailable)
        self.post(builder, "ack", {**mine, "id": "ask-1", "state": "failed"}, 403)
        self.post(reviewer, "ack", {**mine, "id": "ask-1", "state": "failed"}, 403, include_key=False)
        for body in ({**mine, "id": "ask-1"}, {**mine, "id": "ask-1", "state": "failed", "extra": 1},
                     {**mine, "id": "new-1", "state": "queued"}, {**mine, "id": "new-1", "state": "withdrawn"},
                     {**mine, "id": "ask-1", "state": ["failed"]}, {**mine, "id": "../x", "state": "failed"},
                     {**mine, "id": 7, "state": "failed"},
                     {"agent": 7, "id": "ask-1", "state": "failed"}, ["ask-1"]):
            with self.subTest(body=body):
                self.post(reviewer, "ack", body, 400)
        self.assertEqual(self.post(reviewer, "show", {**mine, "id": "ask-1"})["state"], "received")
        self.assertEqual(self.post(reviewer, "show", {**mine, "id": "new-1"})["state"], "queued")

    def test_read_only_machine_can_read_but_cannot_send_and_revoke_refuses_its_credential(self):
        writer = self.machine("builder")
        reader = self.machine("reviewer", send_allowed=False)
        send = {"sender": "builder-work", "recipient": "reviewer-work", "id": "notice", "body": "For review"}
        self.post(writer, "send", send)
        scope = {"agent": "reviewer-work"}
        self.post(reader, "inbox", scope, expected=403, include_key=False)
        self.assertEqual([m["message_id"] for m in self.post(reader, "inbox", scope)["messages"]], ["notice"])
        self.assertEqual(self.post(reader, "show", {**scope, "id": "notice"})["body"], "For review")
        # Acknowledging is the recipient's own bookkeeping, so a machine without the send grant may do it.
        self.assertEqual(self.post(reader, "ack", {**scope, "id": "notice", "state": "received"}),
                         {"message_id": "notice", "state": "received"})
        blocked = {"sender": "reviewer-work", "recipient": "builder-work", "id": "blocked", "body": "No send grant"}
        self.post(reader, "send", blocked, expected=403)
        self.assertEqual(self.post(writer, "inbox", {"agent": "builder-work"})["messages"], [])
        revoked = self.local("remote", "revoke", reader.record["machine_id"], "--project", "demo")
        self.assertTrue(revoked["revoked"])
        for op, body in (("inbox", scope), ("show", {**scope, "id": "notice"}), ("send", blocked),
                         ("ack", {**scope, "id": "notice", "state": "running"}), ("leave", scope)):
            with self.subTest(op=op):
                self.post(reader, op, body, expected=401)
