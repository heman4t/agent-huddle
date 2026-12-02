"""Exercise the v1 send contract at the transaction boundary, using disposable local seats."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind
from agent_huddle.mailbox_ops import _mail
from agent_huddle.netapi import WireError, send_v1
from agent_huddle.team import team_join_registration


class WireSendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        workspace = top / "work"
        workspace.mkdir()
        root = top / "mail"
        create_configuration(root, "demo", ["builder", "reviewer", "reader", "waiting"])
        Mailbox(root, load_configuration(root)).close()
        registration = bind(workspace, root, "demo", "work", {})
        self.seats = {}
        for role in ("builder", "reviewer", "reader"):
            session = "private-session-" + role
            joined = team_join_registration(registration, role, session, None)
            self.seats[role] = SimpleNamespace(root=root, project="demo", role=role, channel=joined["channel"],
                                               identity=joined["identity"], session=session)

    @contextmanager
    def authorized(self, role):
        bound = self.seats[role]
        with _mail(bound, read_only=False) as box:
            self.assertTrue(box.db.in_transaction)
            yield box, bound

    def send(self, ident, *, role="builder", to="reviewer", **fields):
        raw = json.dumps({"id": ident, "sender": self.seats[role].identity, "recipient": self.seats[to].identity,
                          "body": "private message body", **fields}).encode("utf-8")
        return send_v1(raw, authorized_mail=self.authorized(role))

    def test_lost_send_receipt_can_be_retried_through_a_fresh_transaction(self):
        self.send("sent-once")  # The write committed, but the caller never saw the response.
        with _mail(self.seats["builder"], read_only=True) as box:
            first = box.get("demo", "sent-once")
        receipt = self.send("sent-once")
        self.assertEqual(self.send("sent-once", ttl=86400), receipt)
        self.assertEqual(receipt, {"message_id": "sent-once", "state": "queued", "kind": "handoff",
                                   "recipient": "reviewer-work", "recipient_seat": "held",
                                   "created_at": first.created_at, "updated_at": first.updated_at,
                                   "expires_at": first.expires_at})
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "sent-once"), first)
            self.assertEqual(box.db.execute("SELECT count(*) FROM messages").fetchone(), (1,))
        self.assertEqual(first.expires_at, first.created_at + 86400)
        waiting = self.send("for-vacant-seat", recipient="waiting-work")
        self.assertEqual(waiting["recipient_seat"], "vacant")

    def refused(self, status, ident, **fields):
        with self.assertRaises(WireError) as caught:
            self.send(ident, **fields)
        self.assertEqual(caught.exception.status, status)
        return str(caught.exception)

    def test_changing_a_retry_kind_or_relative_lifetime_is_a_conflict(self):
        self.send("claimed-id", kind="request", ttl=60)
        with _mail(self.seats["builder"], read_only=True) as box:
            first = box.get("demo", "claimed-id")
        for fields in ({"kind": "note", "ttl": 60}, {"kind": "request", "ttl": 61}, {"kind": "request"}):
            with self.subTest(fields=fields):
                self.refused(400, "claimed-id", **fields)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "claimed-id"), first)

    def test_fractional_retry_uses_the_same_stored_expiry_as_the_local_mailbox(self):
        receipt = self.send("fractional", ttl=0.5)
        self.assertEqual(self.send("fractional", ttl=0.500000001), receipt)
        self.refused(400, "fractional", ttl=0.25)
        with _mail(self.seats["builder"], read_only=True) as box:
            message = box.get("demo", "fractional")
            self.assertEqual(message.expires_at, message.created_at + 0.5)

    def test_retrying_the_same_answer_with_complete_closes_the_request_only_once(self):
        self.send("ask", kind="request")
        answer = {"role": "reviewer", "to": "builder", "reply_to": "ask"}
        original_receipt = self.send("answer", **answer)
        self.assertEqual(self.send("answer", complete=True, **answer), original_receipt)
        self.assertEqual(self.send("answer", complete=True, **answer), original_receipt)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "ask").state, "completed")
            steps = box.db.execute("SELECT state, reply_id FROM acknowledgments WHERE message_id='ask' "
                                   "ORDER BY event_id").fetchall()
            self.assertEqual(steps, [("received", "answer"), ("running", "answer"), ("completed", "answer")])
            self.assertEqual(box.db.execute("SELECT count(*) FROM messages").fetchone(), (2,))

    def test_a_withdrawn_answer_cannot_complete_its_request_on_retry(self):
        self.send("ask", kind="request")
        answer = {"role": "reviewer", "to": "builder", "reply_to": "ask"}
        self.send("withdrawn-answer", **answer)
        with self.authorized("reviewer") as (box, seat):
            box.withdraw(seat.project, seat.identity, "withdrawn-answer", seat.session)
        self.assertEqual(self.send("withdrawn-answer", **answer)["state"], "withdrawn")
        self.refused(400, "withdrawn-answer", complete=True, **answer)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "ask").state, "queued")
        self.send("replacement-answer", complete=True, **answer)
        self.refused(400, "withdrawn-answer", complete=True, **answer)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "ask").state, "completed")
            self.assertEqual(box.get("demo", "withdrawn-answer").state, "withdrawn")

    def test_failed_completion_rolls_back_the_new_reply_and_its_acknowledgements(self):
        self.send("abandoned", kind="request")
        with self.authorized("reviewer") as (box, seat):
            box.ack(seat.project, seat.identity, "abandoned", "failed", seat.session)
        self.refused(400, "failed-answer", role="reviewer", to="builder", reply_to="abandoned", complete=True)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.db.execute("SELECT message_id, state FROM messages").fetchall(),
                             [("abandoned", "failed")])
            self.assertEqual(box.db.execute("SELECT message_id, state FROM acknowledgments").fetchall(),
                             [("abandoned", "failed")])

    def test_commit_failure_returns_no_receipt_and_rolls_back_the_message(self):
        @contextmanager
        def failed_commit():
            with self.authorized("builder") as scope:
                box, _ = scope
                box.db.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
                box.db.execute("CREATE TABLE child(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
                box.db.execute("INSERT INTO child VALUES(1)")
                yield scope

        raw = b'{"id":"commit-check","body":"hello","sender":"builder-work","recipient":"reviewer-work"}'
        with self.assertRaises(sqlite3.IntegrityError):
            send_v1(raw, authorized_mail=failed_commit())
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.db.execute("SELECT count(*) FROM messages").fetchone(), (0,))

    def test_retired_withdrawn_send_reports_its_outcome_only_for_matching_attributes(self):
        self.send("retired", kind="request", ttl=60)
        with self.authorized("builder") as (box, seat):
            box.withdraw(seat.project, seat.identity, "retired", seat.session)
            box.db.execute("UPDATE messages SET updated_at=updated_at-86401 WHERE message_id='retired'")
            self.assertEqual(box.retire_finished(project=seat.project).retired_messages, 1)

        same = self.refused(400, "retired", kind="request", ttl=60)
        self.assertIn("withdrawn by its sender", same)
        for changed in ({"kind": "note", "ttl": 60}, {"kind": "request", "ttl": 61}):
            with self.subTest(changed=changed):
                error = self.refused(400, "retired", **changed)
                self.assertIn("id cannot be reused", error)
                self.assertNotIn("withdrawn", error)
        with _mail(self.seats["builder"], read_only=True) as box:
            retired = box.get("demo", "retired")
            self.assertEqual((retired.state, retired.body), ("withdrawn", ""))

    def test_failed_completion_retry_reports_that_the_reply_was_already_stored(self):
        self.send("ask", kind="request")
        answer = {"role": "reviewer", "to": "builder", "reply_to": "ask"}
        self.send("answer", **answer)
        with self.authorized("reviewer") as (box, seat):
            stored = box.get(seat.project, "answer")
            box.ack(seat.project, seat.identity, "ask", "failed", seat.session)

        error = self.refused(400, "answer", complete=True, **answer)
        self.assertIn("already failed", error)
        self.assertIn("already stored and is unchanged", error)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.get("demo", "answer"), stored)
            self.assertEqual(box.get("demo", "ask").state, "failed")

    def test_unavailable_reply_targets_are_indistinguishable(self):
        self.send("third-party", role="reader", to="reviewer", body="another seat's private text")
        missing = self.refused(400, "reply", reply_to="missing-target")
        foreign = self.refused(400, "reply", reply_to="third-party")
        self.assertEqual(missing, foreign)
        for private in ("third-party", "missing-target", "another seat's private text", "private-session"):
            self.assertNotIn(private, foreign)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.db.execute("SELECT message_id FROM messages").fetchall(), [("third-party",)])

    def test_a_grant_to_one_seat_cannot_send_as_another_or_as_a_base_identity(self):
        for sender in ("reader-work", "builder"):
            with self.subTest(sender=sender):
                self.refused(403, "forged", sender=sender)
        with _mail(self.seats["builder"], read_only=True) as box:
            self.assertEqual(box.db.execute("SELECT count(*) FROM messages").fetchone(), (0,))

    def test_a_changed_seat_session_refuses_the_write(self):
        self.seats["builder"].session = "stale-session"
        error = self.refused(409, "displaced")
        self.assertNotIn("stale-session", error)


class WireInputTests(unittest.TestCase):
    @contextmanager
    def unexpected_mailbox(self):
        self.fail("a malformed request should be rejected before opening its mailbox")
        yield

    def test_invalid_envelopes_are_refused_without_opening_a_transaction(self):
        fields = {"id": "one", "sender": "writer-work", "recipient": "reader-work", "body": "text"}
        for raw in (b'[]', b'{}', b'\xff', json.dumps({**fields, "session": "private"}).encode(),
                    json.dumps({**fields, "project": "elsewhere"}).encode(),
                    json.dumps({**fields, "body": ["text"]}).encode(),
                    json.dumps({**fields, "body": "\ud800"}).encode(),
                    json.dumps({**fields, "ttl": True}).encode(),
                    json.dumps({**fields, "ttl": float("nan")}).encode(),
                    json.dumps({**fields, "ttl": float("inf")}).encode(),
                    json.dumps({**fields, "complete": 1}).encode(),
                    json.dumps(fields).encode()[:-1] + b',"id":"other"}'):
            with self.subTest(raw=raw):
                with self.assertRaises(WireError) as refusal:
                    send_v1(raw, authorized_mail=self.unexpected_mailbox())
                self.assertEqual(refusal.exception.status, 400)

    def test_envelope_cap_counts_bytes(self):
        with self.assertRaises(WireError) as refusal:
            send_v1(raw_bytes=b" " * (512 * 1024 + 1), authorized_mail=self.unexpected_mailbox())
        self.assertEqual(refusal.exception.status, 413)
