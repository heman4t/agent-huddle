"""Inspect disposable network-enabled mailbox roots without starting a listener or publishing state."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle import diagnostics, netcli, netrotate, pairing, tlspin
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.grants import PairingStore


class NetworkDoctorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "mail"
        create_configuration(self.root, "demo", ["codex", "claude"])
        Mailbox(self.root, load_configuration(self.root)).close()
        self.hub = self.root / "hub"
        self.db = self.root / "network.sqlite3"

    def initialize(self):
        self.hub.mkdir(mode=0o700)
        self.der = tlspin.create(self.hub / "cert.pem", self.hub / "key.pem")
        PairingStore(self.db).initialize()

    def files(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_local_and_service_only_mailboxes_retain_the_local_receipt(self):
        local = diagnostics.doctor(self.root)
        self.assertNotIn("network", local)
        self.hub.mkdir(mode=0o700)
        self.assertEqual(diagnostics.doctor(self.root), local)
        (self.hub / "service.json").write_text("private-service-fixture")
        before = self.files()
        self.assertEqual(diagnostics.doctor(self.root), local)
        self.assertEqual(self.files(), before)

    def test_private_hub_schema_identity_and_listener_are_checked_without_starting_or_writing(self):
        self.initialize()
        netcli._save_endpoint(self.hub, ("192.168.1.40", 9012))
        secret = PairingStore(self.db).create_invite(
            name="private-laptop", project="demo", roles=["codex"], channels=None, aliases={},
            default_channel=None, repo_ids=[], send_allowed=True, addresses=["127.0.0.1:9012"])
        before = self.files()
        with patch("socket.socket", side_effect=AssertionError("doctor opened a socket")):
            report = diagnostics.doctor(self.root)["network"]
        self.assertEqual(report["configured_endpoint"], "192.168.1.40:9012")
        self.assertEqual(report["schema_version"], 2)
        for check in ("grant_schema", "quick_check", "tls_identity", "listener", "rotation", "private_files"):
            self.assertEqual(report["checks"][check], "ok")
        self.assertEqual(self.files(), before)
        for sensitive in (secret, "private-laptop", "PRIVATE KEY", pairing.fingerprint(self.der).hex()):
            self.assertNotIn(sensitive, json.dumps(report))

    def test_version_one_network_database_is_inspected_without_migration(self):
        self.initialize()
        with closing(sqlite3.connect(self.db)) as db, db:
            for table in ("invites", "machines"):
                db.execute(f"ALTER TABLE {table} DROP COLUMN grant_expires_at")
            db.execute("PRAGMA user_version=1")
        before = self.files()
        report = diagnostics.doctor(self.root)["network"]
        self.assertEqual((report["schema_version"], report["configured_endpoint"]), (1, "127.0.0.1:8770"))
        self.assertEqual(self.files(), before)

    def test_schema_and_partial_identity_fail_without_repairs(self):
        self.initialize()
        key = self.hub / "key.pem"
        key.unlink()
        with self.assertRaisesRegex(ValueError, "identity"):
            diagnostics.doctor(self.root)
        self.assertFalse(key.exists())
        (self.hub / "cert.pem").unlink()
        tlspin.create(self.hub / "cert.pem", key)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE invites")
        before = self.files()
        with self.assertRaisesRegex(ValueError, "database|schema"):
            diagnostics.doctor(self.root)
        self.assertEqual(self.files(), before)

    def test_loosened_grant_schema_is_refused(self):
        self.initialize()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE machines")
            db.execute("""CREATE TABLE machines(machine_id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL,
                       project TEXT NOT NULL, secret_hash BLOB, grant_json TEXT NOT NULL, from_cidr TEXT,
                       grant_expires_at REAL)""")
        with self.assertRaisesRegex(ValueError, "schema"):
            diagnostics.doctor(self.root)

    def test_wal_sidecars_are_reported_and_an_active_writer_can_continue(self):
        self.initialize()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        before = self.db.read_bytes()
        self.assertEqual(diagnostics.doctor(self.root)["network"]["sidecars_created"],
                         ["network.sqlite3-shm", "network.sqlite3-wal"])
        self.assertEqual(self.db.read_bytes(), before)
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(diagnostics.doctor(self.root)["network"]["sidecars_created"], [])
            self.assertTrue(writer.in_transaction)

    def test_usable_identity_must_still_match_the_completed_rotation(self):
        self.initialize()
        netrotate.rotate_certificate(self.root, yes=True)
        self.assertEqual(diagnostics.doctor(self.root)["network"]["checks"]["rotation"], "ok")
        for name in ("cert.pem", "key.pem"):
            (self.hub / name).unlink()
        tlspin.create(self.hub / "cert.pem", self.hub / "key.pem")
        before = self.files()
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            diagnostics.doctor(self.root)
        self.assertEqual(self.files(), before)

    def test_endpoint_errors_and_pending_rotations_do_not_disclose_stored_values(self):
        self.initialize()
        listen = self.hub / "listen.json"
        netcli._save_endpoint(self.hub, ("private-invalid-endpoint", 8770))
        with self.assertRaisesRegex(ValueError, "listener") as refused:
            diagnostics.doctor(self.root)
        self.assertNotIn("private-invalid-endpoint", str(refused.exception))
        cli = Path(__file__).resolve().parents[1] / "huddle.py"
        result = subprocess.run([sys.executable, "-B", str(cli), "--root", str(self.root), "doctor"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid saved network listener", result.stdout + result.stderr)
        self.assertNotIn("private-invalid-endpoint", result.stdout + result.stderr)
        listen.unlink()
        token = "a" * 32
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE identity_rotation(singleton INTEGER PRIMARY KEY, token TEXT, pin TEXT, machines INTEGER, invites INTEGER)")
            db.execute("INSERT INTO identity_rotation VALUES(1,?,?,0,0)", (token, pairing.fingerprint(self.der).hex()))
        before = self.files()
        with self.assertRaisesRegex(ValueError, "rotation is incomplete") as pending:
            diagnostics.doctor(self.root)
        self.assertNotIn(token, str(pending.exception))
        self.assertEqual(self.files(), before)

    @unittest.skipIf(os.name == "nt", "POSIX private file mode")
    def test_shared_identity_file_is_refused(self):
        self.initialize()
        (self.hub / "key.pem").chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            diagnostics.doctor(self.root)
