"""Exercise v1 send transactions and pairing admission using disposable local fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind
from agent_huddle.mailbox_ops import _mail
from agent_huddle import netapi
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


class WirePairTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.limiter = netapi.PairRateLimiter(clock=lambda: self.now)
        self.store = Mock()
        self.peer = "192.0.2.10"
        self.fp = bytes(range(32))
        self.fields = {"nonce": "01" * 32, "proof": "ab" * 32}
        self.raw = json.dumps(self.fields).encode()

    def pair(self, raw, peer=None):
        return netapi.pair_v1(raw, peer_ip=peer or self.peer, fingerprint=self.fp, store=self.store,
                              limiter=self.limiter)

    def test_exact_fields_decoded_before_redeem(self):
        self.assertIs(self.pair(self.raw), self.store.redeem.return_value)
        self.store.redeem.assert_called_once_with(
            peer_ip=self.peer, fingerprint=self.fp, nonce=bytes.fromhex(self.fields["nonce"]),
            proof=bytes.fromhex(self.fields["proof"]))

    def test_pairing_json_round_trips_generated_values_and_field_orders(self):
        samples = random.Random(20261204)
        for index in range(64):
            with self.subTest(index=index):
                nonce, proof = samples.randbytes(32), samples.randbytes(32)
                fields = [("nonce", nonce.hex()), ("proof", proof.hex())]
                samples.shuffle(fields)
                body = json.dumps(dict(fields), indent=samples.choice([None, 0, 2, "\t"])).encode()
                self.now += 61
                self.store.reset_mock()
                self.pair(body)
                self.store.redeem.assert_called_once_with(
                    peer_ip=self.peer, fingerprint=self.fp, nonce=nonce, proof=proof)

    def test_only_a_numeric_transport_address_is_used_for_admission_and_storage(self):
        reader = Mock(return_value=self.raw)
        with self.assertRaises(WireError) as caught:
            self.pair(reader, peer="example.invalid")
        self.assertEqual((caught.exception.status, str(caught.exception)), (400, "invalid transport peer address"))
        reader.assert_not_called()
        for _ in range(4):
            self.pair(self.raw)
        self.pair(self.raw, peer="::ffff:192.0.2.10")
        self.assertEqual(self.store.redeem.call_args.kwargs["peer_ip"], self.peer)
        with self.assertRaises(WireError) as caught:
            self.pair(self.raw)
        self.assertEqual(caught.exception.status, 429)

    def test_fixed_field_errors_and_no_storage_on_malformed_input(self):
        cases = [(b'\xff', "invalid JSON request"), (b'{"nonce":0,"nonce":1}', "invalid JSON request"),
                 (b'[]', "pair requires exactly nonce and proof"), (b'{"nonce":0}', "pair requires exactly nonce and proof"),
                 (json.dumps({**self.fields, "extra": 1}).encode(), "pair requires exactly nonce and proof")]
        for key in self.fields:
            for invalid in (None, 42, "ab" * 31, "ab" * 33, "AB" * 32, "g" * 64, "ab" * 32 + "\n"):
                cases.append((json.dumps({**self.fields, key: invalid}).encode(),
                              f"{key} must be 64 lowercase hexadecimal characters"))
        for index, (raw, expected) in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(WireError) as caught:
                self.pair(raw, peer=f"192.0.2.{index + 1}")
            self.assertEqual((caught.exception.status, str(caught.exception)), (400, expected))
        self.store.redeem.assert_not_called()

    def test_limiter_capacity_is_a_positive_integer(self):
        for capacity in (False, True, 0, -1, 2.5, float("inf")):
            with self.subTest(capacity=capacity), self.assertRaises(ValueError):
                netapi.PairRateLimiter(max_sources=capacity)

    def test_scoped_peer_and_invalid_local_pin_are_refused_before_admission(self):
        reader = Mock(return_value=self.raw)
        with self.assertRaises(WireError) as refusal:
            self.pair(reader, peer="fe80::1%en0")
        self.assertEqual(refusal.exception.status, 400)
        for invalid in (b"", bytes(33), bytearray(32)):
            with self.subTest(pin=invalid), self.assertRaises(ValueError):
                netapi.pair_v1(reader, peer_ip=self.peer, fingerprint=invalid, store=self.store, limiter=self.limiter)
        reader.assert_not_called()
        self.store.redeem.assert_not_called()
        for _ in range(5):
            self.pair(self.raw)

    def test_rolling_admission_charges_malformed_and_store_refusals_per_peer(self):
        self.store.redeem.side_effect = WireError(401, "pairing refused")
        for tick in (0, 10, 20, 30, 40):
            self.now = tick
            with self.assertRaises(WireError) as caught:
                self.pair(b"{}" if tick < 40 else self.raw, peer="2001:db8::1")
            self.assertEqual(caught.exception.status, 400 if tick < 40 else 401)
        self.store.redeem.side_effect = None
        self.now = 59.999
        with self.assertRaises(WireError) as caught:
            self.pair(b"{}", peer="2001:0db8:0:0:0:0:0:1")
        self.assertEqual((caught.exception.status, str(caught.exception)), (429, "too many pairing attempts"))
        self.pair(self.raw)
        self.now = 60
        self.pair(self.raw, peer="2001:db8::1")
        with self.assertRaises(WireError) as caught:
            self.pair(self.raw, peer="2001:db8::1")
        self.assertEqual(caught.exception.status, 429)

    def test_size_and_admission_checked_before_read(self):
        limit = 512 * 1024
        padded = self.raw.ljust(limit, b" ")
        reader = Mock(return_value=padded)
        self.pair(reader)
        reader.assert_called_once_with()
        # A transport reader owns HTTP framing and can reject its headers without reading any bytes.
        bad_length = Mock(side_effect=WireError(413, "request exceeds 512 KiB"))
        bad_headers = Mock(side_effect=WireError(400, "invalid request headers"))
        for raw, status in ((bad_length, 413), (padded + b" ", 413),
                            (lambda: padded + b" ", 413), (bad_headers, 400)):
            with self.assertRaises(WireError) as caught:
                self.pair(raw)
            self.assertEqual(caught.exception.status, status)
        reader.reset_mock()
        with self.assertRaises(WireError) as caught:
            self.pair(reader)
        self.assertEqual(caught.exception.status, 429)
        reader.assert_not_called()
        self.assertEqual(self.store.redeem.call_count, 1)

    def test_active_sources_survive_capacity_and_expired_sources_make_room(self):
        self.limiter = netapi.PairRateLimiter(clock=lambda: self.now, max_sources=2)
        for _ in range(5):
            self.pair(self.raw)
        self.now = 1
        self.pair(self.raw, peer="192.0.2.11")
        for peer in ("192.0.2.12", self.peer):
            with self.assertRaises(WireError) as caught:
                self.pair(self.raw, peer=peer)
            self.assertEqual(caught.exception.status, 429)
        self.now = 60
        self.pair(self.raw, peer="192.0.2.12")
        self.pair(self.raw, peer="192.0.2.11")

    def test_concurrent_requests_admit_exactly_five(self):
        barrier = threading.Barrier(12)

        def attempt(_):
            barrier.wait(timeout=5)
            try:
                self.pair(self.raw)
            except WireError as error:
                return error.status
            return 200

        with ThreadPoolExecutor(max_workers=12) as pool:
            statuses = list(pool.map(attempt, range(12)))
        self.assertEqual(sorted(statuses), [200] * 5 + [429] * 7)
