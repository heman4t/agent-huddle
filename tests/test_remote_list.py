"""Operator machine listings through the CLI, on disposable local projects."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind


class RemoteListTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.root = self.top / "mail"
        self.workspace = self.top / "work"
        self.workspace.mkdir()
        create_configuration(self.root, "demo", ["builder", "reviewer"])
        self.explicit = ["--root", str(self.root), "remote", "list", "--project", "demo"]

    def cli(self, *args, cwd=None, ok=True):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
               "HOME": str(self.top), "USERPROFILE": str(self.top)}
        result = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", *args], cwd=cwd or self.workspace,
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 2, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def bind_workspace(self):
        Mailbox(self.root, load_configuration(self.root)).close()
        bind(self.workspace, self.root, "demo", None, {})
        (self.root / "mailbox.sqlite3").unlink()  # Listing must still work without recreating the mailbox.

    def test_explicit_root_and_bound_subdirectory_list_an_uninitialized_store_without_writes(self):
        self.bind_workspace()
        subdir = self.workspace / "subdir"
        subdir.mkdir()
        empty = {"project": "demo", "machines": []}
        self.assertEqual(self.cli(*self.explicit, cwd=self.top), empty)
        self.assertEqual(self.cli("remote", "list", cwd=subdir), empty)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json"])

    def test_scope_must_resolve_to_one_project(self):
        self.assertIn("binding", self.cli("remote", "list", ok=False)["error"])
        self.assertIn("--project", self.cli("--root", str(self.root), "remote", "list", ok=False)["error"])
        self.bind_workspace()
        self.assertIn("project", self.cli("remote", "list", "--project", "other", ok=False)["error"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json"])

    def test_paired_machines_are_project_scoped_and_only_public_fields_are_printed(self):
        from agent_huddle import pairing
        from agent_huddle.grants import PairingStore

        path = self.root / "network.sqlite3"
        store = PairingStore(path)
        store.initialize()
        for project in ("other", "demo"):
            code = store.create_invite(name=project + "-laptop", project=project, roles=["builder"],
                                       channels=["work"], aliases={}, default_channel="work", repo_ids=[],
                                       send_allowed=False, addresses=["127.0.0.1:8770"])
            nonce = pairing.new_nonce()
            fp = pairing.fingerprint(b"fixture certificate")
            reply = store.redeem(peer_ip="127.0.0.1", fingerprint=fp, nonce=nonce,
                                 proof=pairing.client_proof(pairing.invite_key(code), fp, nonce))
        before = path.read_bytes()
        self.assertEqual(self.cli(*self.explicit), {"project": "demo", "machines": [
            {"project": "demo", "machine_id": reply["machine_id"], "name": "demo-laptop"}]})
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / "mailbox.sqlite3").exists())
