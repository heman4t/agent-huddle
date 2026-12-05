"""Pairing transactions on a disposable private SQLite store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_huddle import pairing
from agent_huddle.cli import Mailbox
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

    @unittest.skipIf(os.name == "nt", "POSIX unlink and hard-link semantics")
    def test_disappearing_sqlite_journal_is_rechecked_before_validating_its_replacement(self):
        journal = self.path.with_name(self.path.name + "-journal")
        with journal.open("xb") as transient:
            journal.unlink()
            unlinked = os.fstat(transient.fileno())
        original = Path.lstat
        for replacement in ("missing", "private", "hardlink", "symlink"):
            with self.subTest(replacement=replacement):
                journal.unlink(missing_ok=True)
                if replacement == "private":
                    journal.touch(mode=0o600)
                elif replacement == "hardlink":
                    other = self.path.with_name("other")
                    other.touch(mode=0o600)
                    os.link(other, journal)
                elif replacement == "symlink":
                    journal.symlink_to(self.path)
                first = True

                def observed(path):
                    nonlocal first
                    if first and path == journal:
                        first = False
                        return unlinked
                    return original(path)

                with patch.object(Path, "lstat", observed):
                    if replacement in ("missing", "private"):
                        self.store._files(self.path)
                    else:
                        with self.assertRaises(ValueError):
                            self.store._files(self.path)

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

    def test_authenticate_returns_only_the_persisted_public_grant_in_a_read_transaction(self):
        reply, _ = self.redeem(self.invite(from_cidr="192.0.2.0/24"))
        expected = {key: value for key, value in reply.items() if key not in ("credential", "server_proof")}
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            before = self.path.read_bytes()
            principal = self.store.authenticate(reply["credential"], peer_ip="192.0.2.9")
            self.assertEqual(principal, expected)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn(reply["credential"], repr(principal))

    def auth_refused(self, token, peer_ip="192.0.2.8"):
        with self.assertRaises(WireError) as caught:
            self.store.authenticate(token, peer_ip=peer_ip)
        self.assertEqual(caught.exception.status, 401)
        return str(caught.exception)

    def test_wrong_secret_machine_source_and_revocation_give_the_same_public_error(self):
        reply, _ = self.redeem(self.invite(from_cidr="192.0.2.0/24"))
        token, mid = reply["credential"], reply["machine_id"]
        unknown = "1" * 32 if mid != "1" * 32 else "2" * 32
        other_secret = token[:-1] + ("1" if token[-1] != "1" else "2")
        errors = [self.auth_refused(v) for v in (None, "", token + "\n", token.upper(), other_secret,
                                                   token.replace(mid, unknown))]
        errors.append(self.auth_refused(token, peer_ip="198.51.100.8"))
        self.store.revoke(mid, project="demo")
        errors.append(self.auth_refused(token))
        self.assertEqual(len(set(errors)), 1)
        self.assertNotIn(mid, errors[0])
        self.assertNotIn(token, errors[0])

    def test_revoking_a_unique_project_name_returns_its_id_and_leaves_the_other_project_untouched(self):
        first, _ = self.redeem(self.invite())
        other, _ = self.redeem(self.invite(project="other"))
        self.assertEqual(self.store.revoke("laptop", project="demo"),
                         {"project": "demo", "machine_id": first["machine_id"], "revoked": True})
        self.assertEqual(self.store.revoke("laptop", project="demo"),
                         {"project": "demo", "machine_id": None, "revoked": False})
        self.assertEqual(self.store.list_machines(project="other")[0]["machine_id"], other["machine_id"])
        absent = self.path.parent / "absent" / "network.sqlite3"
        self.assertFalse(PairingStore(absent).revoke("laptop", project="demo")["revoked"])
        self.assertFalse(absent.parent.exists())

    def test_duplicate_names_require_an_id_and_an_id_retry_never_selects_another_machines_name(self):
        first, _ = self.redeem(self.invite())
        second, _ = self.redeem(self.invite())
        mid = first["machine_id"]
        named_after_id, _ = self.redeem(self.invite(name=mid))
        with self.assertRaisesRegex(ValueError, "ambiguous.*machine id"):
            self.store.revoke("laptop", project="demo")
        self.assertEqual(len(self.store.list_machines(project="demo")), 3)
        self.assertTrue(self.store.revoke(mid, project="demo")["revoked"])
        self.assertFalse(self.store.revoke(mid, project="demo")["revoked"])
        self.assertEqual(self.store.revoke("laptop", project="demo")["machine_id"], second["machine_id"])
        self.assertEqual(self.store.list_machines(project="demo")[0]["machine_id"], named_after_id["machine_id"])

    def test_revocation_is_project_scoped_repeatable_and_preserves_other_grants(self):
        first, _ = self.redeem(self.invite())
        second, _ = self.redeem(self.invite(project="other"))
        mid = first["machine_id"]
        wrong = self.store.revoke(mid, project="other")
        self.assertEqual(wrong, {"project": "other", "machine_id": mid, "revoked": False})
        self.assertEqual(self.store.authenticate(first["credential"], peer_ip="192.0.2.8")["project"], "demo")
        for expected in (True, False):
            self.assertEqual(self.store.revoke(mid, project="demo"),
                             {"project": "demo", "machine_id": mid, "revoked": expected})
        self.assertEqual(self.store.list_machines(project="demo"), [])
        self.assertEqual(self.store.authenticate(second["credential"], peer_ip="192.0.2.8")["project"], "other")

    def test_grant_expiry_and_invite_lifetime_are_independent(self):
        with patch("agent_huddle.grants.time.time", return_value=100):
            first, _ = self.redeem(self.invite(ttl=1, grant_expires_at=200))
            short = self.invite(ttl=600, grant_expires_at=150)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT expires, grant_expires_at FROM invites WHERE invite_key=?",
                                            (pairing.invite_key(short),)).fetchone(), (700, 150))
            unlimited, _ = self.redeem(self.invite(ttl=1))
        with patch("agent_huddle.grants.time.time", return_value=150):
            self.assertEqual(self.store.authenticate(first["credential"], peer_ip="192.0.2.8")["project"], "demo")
            self.refused(short)
        with patch("agent_huddle.grants.time.time", return_value=200):
            expired = self.auth_refused(first["credential"])
            self.assertEqual(expired, self.auth_refused("wrong"))
            self.assertEqual(self.store.authenticate(unlimited["credential"], peer_ip="192.0.2.8")["project"], "demo")
            for bad in (True, 0, 200, float("inf"), float("nan"), 10**1000):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    self.invite(grant_expires_at=bad)

    def test_authentication_fails_closed_if_the_persisted_project_and_grant_disagree(self):
        reply, _ = self.redeem(self.invite())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE machines SET project='other'")
        with self.assertRaises(WireError) as caught:
            self.store.authenticate(reply["credential"], peer_ip="192.0.2.8")
        self.assertEqual(caught.exception.status, 500)
        self.assertNotIn(reply["credential"], str(caught.exception))

    def test_authentication_reports_corrupt_stored_values_without_echoing_them(self):
        reply, _ = self.redeem(self.invite())
        with closing(sqlite3.connect(self.path)) as db:
            original_hash, = db.execute("SELECT secret_hash FROM machines").fetchone()
        for invalid in ("UPDATE hub SET hub_id='fixture-corruption'",
                        "UPDATE machines SET grant_expires_at='fixture-corruption'",
                        "UPDATE machines SET secret_hash='fixture-corruption'"):
            with self.subTest(invalid=invalid):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE hub SET hub_id=?", (reply["hub_id"],))
                    db.execute("UPDATE machines SET grant_expires_at=NULL, secret_hash=?", (original_hash,))
                    db.execute(invalid)
                with self.assertRaises(WireError) as caught:
                    self.store.authenticate(reply["credential"], peer_ip="192.0.2.8")
                self.assertEqual((caught.exception.status, str(caught.exception)), (500, "pairing store failure"))

    def test_migrate_a_version_one_store_with_a_paired_machine_and_a_live_invite(self):
        # Create the previous released file layout independently of the current initializer.
        legacy = self.path.with_name("version1.sqlite3")
        legacy.touch(mode=0o600)
        hub, machine, secret = "a" * 32, "b" * 32, "c" * 64
        credential = f"ah1_{machine}_{secret}"
        code, grant = pairing.new_code(), json.dumps(self.grant)
        with closing(sqlite3.connect(legacy)) as db, db:
            db.executescript("""
                CREATE TABLE hub(singleton INTEGER PRIMARY KEY CHECK(singleton=1), hub_id TEXT NOT NULL);
                CREATE TABLE invites(invite_key BLOB PRIMARY KEY NOT NULL, expires REAL NOT NULL, name TEXT NOT NULL,
                                     grant_json TEXT NOT NULL, from_cidr TEXT);
                CREATE TABLE machines(machine_id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, project TEXT NOT NULL,
                                      secret_hash BLOB NOT NULL, grant_json TEXT NOT NULL, from_cidr TEXT);
                PRAGMA user_version=1;
            """)
            db.execute("PRAGMA application_id=0x41484E31")
            db.execute("INSERT INTO hub VALUES(1,?)", (hub,))
            db.execute("INSERT INTO invites VALUES(?,?,?,?,?)",
                       (pairing.invite_key(code), time.time() + 600, "next", grant, None))
            db.execute("INSERT INTO machines VALUES(?,?,?,?,?,?)",
                       (machine, "existing", "demo", hashlib.sha256(secret.encode()).digest(), grant, None))
        self.store = PairingStore(legacy)
        before = legacy.read_bytes()
        self.assertEqual(self.store.authenticate(credential, peer_ip="192.0.2.8"), {**self.grant, "machine_id": machine,
                                                                                   "hub_id": hub})
        self.assertEqual(legacy.read_bytes(), before)  # A read never migrates or writes the hub.
        self.make_mailbox()
        with self.store.seat_transaction(credential, peer_ip="192.0.2.8") as (db, principal):
            self.assertEqual(principal["machine_id"], machine)
            self.assertEqual(db.execute("PRAGMA net.user_version").fetchone(), (1,))
        self.assertEqual(legacy.read_bytes(), before)
        self.store.initialize()
        self.store.initialize()
        self.assertEqual(self.store.authenticate(credential, peer_ip="192.0.2.8")["machine_id"], machine)
        next_reply, _ = self.redeem(code)
        self.assertEqual(next_reply["hub_id"], hub)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT count(*) FROM machines").fetchone(), (2,))

    def test_operator_can_diagnose_bad_files_but_wire_reads_only_report_store_failure(self):
        reply, _ = self.redeem(self.invite())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "^unsupported pairing store version$"):
            self.store.initialize()
        with self.assertRaisesRegex(ValueError, "^unsupported pairing store version$"):
            self.store.list_machines(project="demo")
        with self.assertRaises(WireError) as wire:
            self.store.authenticate(reply["credential"], peer_ip="192.0.2.8")
        self.assertEqual((wire.exception.status, str(wire.exception)), (500, "pairing store failure"))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA application_id=42")
        with self.assertRaisesRegex(ValueError, "^expected an empty file or an existing pairing store$"):
            self.store.initialize()
        with self.assertRaisesRegex(ValueError, "^unrecognized pairing store$"):
            self.store.list_machines(project="demo")
        if os.name != "nt":
            self.path.chmod(0o644)
            message = "^the pairing store requires a private directory and private regular files$"
            with self.assertRaisesRegex(ValueError, message):
                self.store.list_machines(project="demo")

    def test_repository_ids_refuse_scoped_ipv6_and_noncanonical_unambiguous_ports(self):
        from agent_huddle.grants import grant_fields
        for value in ("fd00::1%en0/Team/Repo", "fd00::1:00080/Team/Repo"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                grant_fields(**{**self.grant, "repo_ids": [value]})
        literal = "fd00:0000:0000:0000:0000:0000:0000:0001/Team/Repo"
        self.assertEqual(grant_fields(**{**self.grant, "repo_ids": [literal]})["repo_ids"], [literal])

    def test_redeem_checks_all_trusted_proof_inputs_before_entering_the_database(self):
        base = dict(peer_ip="192.0.2.8", fingerprint=self.fp, nonce=bytes(32), proof=bytes(32))
        with patch.object(self.store, "_connection", side_effect=AssertionError("opened store")):
            for field in ("fingerprint", "nonce", "proof"):
                for value in (b"x" * 31, b"x" * 33, "x" * 32):
                    with self.subTest(field=field, value_type=type(value)), self.assertRaises(ValueError):
                        self.store.redeem(**{**base, field: value})

    def test_ipv4_mapped_transport_uses_the_ipv4_grant_for_pairing_and_authentication(self):
        reply, _ = self.redeem(self.invite(from_cidr="192.0.2.0/24"), "::ffff:192.0.2.8")
        self.assertEqual(self.store.authenticate(reply["credential"], peer_ip="::ffff:192.0.2.8")["project"], "demo")

    def make_mailbox(self):
        Mailbox(self.path.parent, {"demo": {"builder"}}).close()
        return self.path.with_name("mailbox.sqlite3")

    def put_seat(self, db, machine, identity, session):
        db.execute("INSERT INTO seats VALUES('demo',?,?,0)", (identity, session))
        db.execute("INSERT INTO remote_seats(project,identity,machine_id,session,renewed_at,role) "
                   "VALUES('demo',?,?,?,0,'builder')", (identity, machine, session))

    def test_seat_transaction_locks_the_grant_and_rolls_back_mail_on_failure(self):
        mailbox = self.make_mailbox()
        paired, _ = self.redeem(self.invite(from_cidr="192.0.2.0/24"))
        with self.assertRaises(WireError) as denied:
            with self.store.seat_transaction(paired["credential"], peer_ip="203.0.113.9"):
                self.fail("wrong transport peer")
        self.assertEqual(denied.exception.status, 401)
        with closing(sqlite3.connect(mailbox)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='remote_seats'").fetchone())
        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            with self.store.seat_transaction(paired["credential"], peer_ip="192.0.2.8") as (db, principal):
                self.assertEqual(principal, self.store.authenticate(paired["credential"], peer_ip="192.0.2.8"))
                self.assertEqual(db.execute("SELECT name FROM pragma_database_list WHERE seq=0").fetchone(), ("main",))
                with closing(sqlite3.connect(self.path, timeout=0)) as competing:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        competing.execute("BEGIN IMMEDIATE")
                self.put_seat(db, principal["machine_id"], "builder-work", "demo-session")
                raise RuntimeError("injected failure")
        with closing(sqlite3.connect(mailbox)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM seats").fetchone(), (0,))

    def test_seat_transaction_never_creates_missing_databases_or_directories(self):
        paired, _ = self.redeem(self.invite())
        absent = self.path.with_name("mailbox.sqlite3")
        with self.assertRaises(WireError) as refused:
            with self.store.seat_transaction(paired["credential"], peer_ip="192.0.2.8"):
                self.fail("missing mailbox")
        self.assertEqual(refused.exception.status, 500)
        self.assertFalse(absent.exists())
        self.make_mailbox()
        self.path.unlink()
        with self.assertRaises(WireError):
            with self.store.seat_transaction(paired["credential"], peer_ip="192.0.2.8"):
                self.fail("missing network store")
        self.assertFalse(self.path.exists())
        missing = self.path.parent / "absent"
        with self.assertRaises(WireError):
            with PairingStore(missing / self.path.name).seat_transaction(paired["credential"], peer_ip="192.0.2.8"):
                self.fail("missing directory")
        self.assertFalse(missing.exists())

    def test_revoke_releases_only_exact_seats_and_drops_stale_ledger_entries(self):
        mailbox = self.make_mailbox()
        first, _ = self.redeem(self.invite())
        other, _ = self.redeem(self.invite())
        with self.store.seat_transaction(first["credential"], peer_ip="192.0.2.8") as (db, principal):
            self.put_seat(db, principal["machine_id"], "builder-work", "first")
            self.put_seat(db, principal["machine_id"], "builder-rebound", "old")
            self.put_seat(db, other["machine_id"], "builder-other", "other")
            db.execute("UPDATE seats SET session='local' WHERE identity='builder-rebound'")
            db.execute("INSERT INTO seats VALUES('demo','builder-local','prior-cli',0)")
            db.execute("INSERT INTO messages VALUES('demo','id','builder-local','builder-work',NULL,'body',0,"
                       "100,'received',0,'handoff')")
            db.execute("INSERT INTO acknowledgments VALUES(1,'demo','id','builder-work','received',0,NULL)")
        self.assertTrue(self.store.revoke(first["machine_id"], project="demo")["revoked"])
        with closing(sqlite3.connect(mailbox)) as db:
            self.assertEqual(set(db.execute("SELECT session FROM seats")), {("local",), ("other",), ("prior-cli",)})
            self.assertEqual(db.execute("SELECT machine_id FROM remote_seats").fetchall(), [(other["machine_id"],)])
            self.assertEqual(db.execute("SELECT body FROM messages").fetchall(), [("body",)])
            self.assertEqual(db.execute("SELECT state FROM acknowledgments").fetchall(), [("received",)])

    def test_interrupted_wal_revoke_recovers_on_retry_restart_or_another_authorized_join(self):
        mailbox = self.make_mailbox()
        other, _ = self.redeem(self.invite(name="other"))
        with closing(sqlite3.connect(mailbox)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        for recover in ("name", "restart", "join"):
            with self.subTest(recovery=recover):
                paired, _ = self.redeem(self.invite())
                with self.store.seat_transaction(paired["credential"], peer_ip="192.0.2.8") as (db, principal):
                    self.put_seat(db, principal["machine_id"], "builder-work", "held")
                with closing(sqlite3.connect(mailbox)) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    with patch("agent_huddle.grants._BUSY_SECONDS", 0.01), self.assertRaises(WireError) as failed:
                        self.store.revoke("laptop", project="demo")
                    self.assertEqual(failed.exception.status, 503)
                    self.assertIn("credential revoked", str(failed.exception))
                    self.assertIn(paired["machine_id"], str(failed.exception))
                    self.assertEqual(self.auth_refused(paired["credential"]), "machine authentication refused")
                    self.assertEqual(blocker.execute("SELECT count(*) FROM seats").fetchone(), (1,))
                if recover == "name":
                    self.assertFalse(self.store.revoke("laptop", project="demo")["revoked"])
                elif recover == "restart":
                    PairingStore(self.path).initialize()
                else:
                    with self.store.seat_transaction(other["credential"], peer_ip="192.0.2.8") as (db, _):
                        self.assertEqual(db.execute("SELECT count(*) FROM seats").fetchone(), (0,))
                with closing(sqlite3.connect(mailbox)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM seats").fetchone(), (0,))
                    self.assertEqual(db.execute("SELECT count(*) FROM remote_seats").fetchone(), (0,))
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
