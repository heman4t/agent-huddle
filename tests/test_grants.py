"""Pairing transactions on a disposable private SQLite store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_huddle import pairing
from agent_huddle.netapi import WireError
from agent_huddle.grants import PairingStore


class PairingStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "hub" / "network.sqlite3"
        self.store = PairingStore(self.path)
        self.store.initialize()
        self.fp = pairing.fingerprint(b"fixture certificate")
        self.grant = dict(project="demo", roles=["builder"], channels=["work"], aliases={"codex": "builder"},
                          default_channel="work", repo_ids=["github.com/example/demo"], send_allowed=False,
                          addresses=["hub.local:8770", "[fd00::1]:8770"])

    def invite(self, **extra):
        return self.store.create_invite(**{"name": "laptop", **self.grant, **extra})

    def redeem(self, code, ip="192.0.2.8"):
        nonce = pairing.new_nonce()
        key = pairing.invite_key(code)
        return self.store.redeem(peer_ip=ip, fingerprint=self.fp, nonce=nonce,
                                 proof=pairing.client_proof(key, self.fp, nonce)), nonce

    def refused(self, code, ip="192.0.2.8"):
        with self.assertRaises(WireError) as caught:
            self.redeem(code, ip)
        self.assertEqual((caught.exception.status, str(caught.exception)), (401, "pairing refused"))

    def test_atomic_redemption_returns_grant_and_proof_and_stores_only_a_hash(self):
        code = self.invite(from_cidr="192.0.2.0/24")
        self.refused(code, "198.51.100.4")
        reply, nonce = self.redeem(code)
        self.assertEqual(reply.keys(), self.grant.keys() | {"credential", "hub_id", "machine_id", "server_proof"})
        for field, value in self.grant.items():
            self.assertEqual(reply[field], value)
        credential = reply["credential"]
        prefix, mid, secret = credential.split("_")
        self.assertEqual((prefix, mid), ("ah1", reply["machine_id"]))
        self.assertEqual(len(bytes.fromhex(secret)), 32)
        self.assertEqual(reply["server_proof"], pairing.server_proof(pairing.invite_key(code), self.fp,
                                                                     nonce, credential).hex())
        self.refused(code)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT secret_hash, from_cidr FROM machines").fetchone(),
                             (hashlib.sha256(secret.encode("ascii")).digest(), "192.0.2.0/24"))
            self.assertEqual(db.execute("SELECT count(*) FROM invites").fetchone(), (0,))
        data = self.path.read_bytes()
        for private in (code.encode("ascii"), pairing.invite_key(code), secret.encode("ascii")):
            self.assertNotIn(private, data)
        self.store.initialize()
        next_reply, _ = self.redeem(self.invite(name="another"))
        self.assertEqual(next_reply["hub_id"], reply["hub_id"])
        self.assertNotEqual(next_reply["machine_id"], reply["machine_id"])

    def test_expired_entries_are_removed_even_when_redemption_is_refused(self):
        with patch("agent_huddle.grants.time.time", return_value=100):
            code = self.invite(ttl=1)
        with patch("agent_huddle.grants.time.time", return_value=101):
            self.refused(code)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invites").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM machines").fetchone(), (0,))

    def test_concurrent_redemptions_create_a_single_machine(self):
        code = self.invite()
        gate = threading.Barrier(2)

        def attempt(_):
            gate.wait(timeout=5)
            try:
                self.redeem(code)
                return 200
            except WireError as error:
                return error.status

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(2))), [200, 401])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM machines").fetchone(), (1,))

    def test_a_full_store_preserves_live_invites_and_reuses_expired_slots(self):
        with patch("agent_huddle.grants.time.time", return_value=100):
            first = self.invite(ttl=2)
            for _ in range(63):
                self.invite()
            with self.assertRaises(ValueError):
                self.invite()
            self.refused(pairing.new_code())
        with patch("agent_huddle.grants.time.time", return_value=102):
            replacement = self.invite()
            self.refused(first)
            self.redeem(replacement)

    def test_failed_machine_insert_rolls_back_consumption(self):
        code = self.invite()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fixture BEFORE INSERT ON machines BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(WireError) as caught:
            self.redeem(code)
        self.assertEqual(caught.exception.status, 500)
        self.assertNotIn("fixture", str(caught.exception))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TRIGGER fixture")
        self.redeem(code)

    def test_invalid_addresses_and_lifetime_are_refused_before_storage(self):
        for values in ({"addresses": []}, {"addresses": ["HUB.local:8770"]},
                       {"addresses": ["hub.local:8770"] * 2}, {"addresses": [f"h{i}:1" for i in range(9)]},
                       {"ttl": 0}, {"ttl": 601}, {"ttl": True}, {"from_cidr": "bad"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.invite(**values)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invites").fetchone(), (0,))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_store_files_are_private_and_an_insecure_existing_store_is_refused(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.store.initialize()

    def test_list_is_project_scoped_read_only_and_does_not_create_an_absent_database(self):
        absent = self.path.parent / "missing" / "network.sqlite3"
        self.assertEqual(PairingStore(absent).list_machines(project="demo"), [])
        self.assertFalse(absent.parent.exists())
        first, _ = self.redeem(self.invite())
        self.redeem(self.invite(project="other"))
        before = (self.path.read_bytes(), self.path.stat().st_mtime_ns, list(self.path.parent.iterdir()))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")  # a concurrent writer blocks other writers, never this read
            self.assertEqual(self.store.list_machines(project="demo"),
                             [{"machine_id": first["machine_id"], "name": "laptop", "project": "demo"}])
            self.assertEqual(self.store.list_machines(project="absent"), [])
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns, list(self.path.parent.iterdir())), before)

    def test_contention_is_busy_and_does_not_consume_the_invite(self):
        code = self.invite()
        with closing(sqlite3.connect(self.path)) as db, patch("agent_huddle.grants._BUSY_SECONDS", 0):
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(WireError) as caught:
                self.redeem(code)
            self.assertEqual(caught.exception.status, 503)
        self.redeem(code)

    def test_expiry_is_sampled_only_after_the_write_lock_is_held(self):
        from agent_huddle import grants
        with patch("agent_huddle.grants.time.time", return_value=100):
            code = self.invite(ttl=1)
        called = threading.Event()
        clock = [100]
        connect = sqlite3.connect

        def instrument(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: called.set() if sql == "BEGIN IMMEDIATE" else None)
            return db

        with closing(connect(self.path)) as blocker, ThreadPoolExecutor(1) as pool:
            blocker.execute("BEGIN IMMEDIATE")
            with patch.object(grants.sqlite3, "connect", side_effect=instrument), \
                    patch.object(grants.time, "time", side_effect=lambda: clock[0]):
                result = pool.submit(self.refused, code)
                try:
                    self.assertTrue(called.wait(2))
                    clock[0] = 101
                finally:
                    blocker.rollback()
                result.result(timeout=2)

    def test_null_channels_allow_future_channels_and_an_empty_list_grants_none(self):
        for scope, default in ((None, "later"), ([], None)):
            with self.subTest(scope=scope):
                code = self.invite(channels=scope, default_channel=default)
                reply, _ = self.redeem(code)
                self.assertEqual(reply["channels"], scope)
                self.assertEqual(reply["default_channel"], default)
        for scope, default in ((None, "not a channel"), ([], "later")):
            with self.subTest(scope=scope, default=default), self.assertRaises(ValueError):
                self.invite(channels=scope, default_channel=default)

    def test_repository_ids_preserve_path_case_and_nondefault_ports_and_reject_local_paths(self):
        for origin, expected in (("https://GIT.example:443/Org/Repo.git", "git.example/Org/Repo"),
                                 ("ssh://git@GIT.example:443/Org/Repo.git", "git.example:443/Org/Repo"),
                                 ("git.example:443/Org/Repo", "git.example:443/Org/Repo"),
                                 ("git@GIT.example:Org/Repo.git", "git.example/Org/Repo"),
                                 ("ssh://git@[fd00::1]/Org/Repo.git", "fd00::1/Org/Repo"),
                                 ("https://[fd00::1]:54321/Org/Repo.git", "fd00::1:54321/Org/Repo"),
                                 ("fd00::1:54321/Org/Repo", "fd00::1:54321/Org/Repo")):
            with self.subTest(origin=origin):
                reply, _ = self.redeem(self.invite(repo_ids=[origin]))
                self.assertEqual(reply["repo_ids"], [expected])
        for origin in ("/tmp/project", "C:/work/demo", "example:/", "not a host/repo", "file:///tmp/demo"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                self.invite(repo_ids=[origin])

    def test_oversized_grant_is_refused_before_an_invite_is_created(self):
        with self.assertRaisesRegex(ValueError, "512 KiB"):
            self.invite(repo_ids=["example.test/" + "x" * (512 * 1024)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invites").fetchone(), (0,))

    def test_an_unrecognized_store_is_not_replaced_or_reported_as_an_invalid_proof(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA application_id=42")
        before = self.path.read_bytes()
        with self.assertRaises(WireError) as caught:
            self.redeem(pairing.new_code())
        self.assertEqual(caught.exception.status, 500)
        with self.assertRaises(ValueError):
            self.store.initialize()
        self.assertEqual(self.path.read_bytes(), before)
