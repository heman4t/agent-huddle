"""Pair an invited machine over TLS using an isolated hub and its actual grant store."""
import errno
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock

from agent_huddle import pairing, tlspin
from agent_huddle.grants import PairingStore
from agent_huddle.netapi import MAX_FRAME
from agent_huddle.remote import pair_remote
from agent_huddle.server import HubLimits, PairingServer, bind_address


class ListenerTests(unittest.TestCase):
    def test_peer_disconnect_during_write_shutdown_is_quiet(self):
        server = MagicMock()
        connection = server.tls.wrap_socket.return_value.__enter__.return_value
        connection.shutdown.side_effect = OSError(errno.ENOTCONN, "peer disconnected")
        PairingServer.finish_request(server, MagicMock(), ("127.0.0.1", 12345))
        connection.shutdown.assert_called_once()
        connection.shutdown.side_effect = OSError(errno.EBADF, "unexpected socket failure")
        with self.assertRaises(OSError):
            PairingServer.finish_request(server, MagicMock(), ("127.0.0.1", 12345))

    def test_only_numeric_loopback_and_private_listener_addresses_are_allowed(self):
        for host in ("127.0.0.1", "::1", "192.168.1.3", "100.100.0.10", "fd00::1"):
            self.assertEqual(bind_address(host), host)
        for host in ("localhost", "0.0.0.0", "::", "8.8.8.8", "224.0.0.1", "fe80::1%en0"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                bind_address(host)

    def test_connection_limits_release_capacity_for_the_same_and_other_peers(self):
        limits = HubLimits()
        for octet in range(1, 9):
            for _ in range(16):
                self.assertTrue(limits.acquire(f"192.168.0.{octet}"))
            self.assertFalse(limits.acquire(f"192.168.0.{octet}"))
        self.assertFalse(limits.acquire("192.168.0.9"))
        limits.release("192.168.0.1")
        self.assertTrue(limits.acquire("192.168.0.1"))
        limits.release("192.168.0.1")
        self.assertTrue(limits.acquire("192.168.0.9"))


class PairingTransportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cert, key = root / "cert.pem", root / "key.pem"
        self.der = tlspin.create(cert, key)
        self.store = PairingStore(root / "network.sqlite3")
        self.store.initialize()
        hub = PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=key, store=self.store)
        self.addCleanup(hub.server_close)
        thread = threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(hub.shutdown)
        self.address = hub.server_address[:2]
        self.code = self.store.create_invite(
            name="laptop", project="demo", roles=["builder"], channels=None, aliases={},
            default_channel=None, repo_ids=["example.test/org/repo"], send_allowed=False,
            addresses=[pairing.format_address(*self.address)], from_cidr="127.0.0.0/8")

    def request(self, body, *, headers=None, path="/v1/pair", method="POST"):
        client = http.client.HTTPSConnection(*self.address, timeout=5, context=tlspin.pinned_context(self.der))
        try:
            client.connect()
            tlspin.check_pin(client.sock, self.der)
            client.request(method, path, body=body, headers={
                "X-Huddle-Protocol": "1", "Content-Type": "application/json", **(headers or {})})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_pair_over_tls_verifies_the_reply_and_consumes_the_invite(self):
        key = pairing.invite_key(self.code)
        pin, nonce = pairing.fingerprint(self.der), pairing.new_nonce()
        body = json.dumps({"nonce": nonce.hex(), "proof": pairing.client_proof(key, pin, nonce).hex()})
        status, reply = self.request(body)
        self.assertEqual(status, 200)
        self.assertEqual(reply["addresses"], [pairing.format_address(*self.address)])
        self.assertEqual(reply["roles"], ["builder"])
        self.assertIs(reply["send_allowed"], False)
        self.assertTrue(pairing.proof_matches(pairing.from_hex(reply["server_proof"]),
                                              pairing.server_proof(key, pin, nonce, reply["credential"])))
        self.assertEqual(self.request(body)[0], 401)
        self.assertEqual([row["machine_id"] for row in self.store.list_machines(project="demo")],
                         [reply["machine_id"]])

    def test_client_pairs_from_the_hubs_formatted_invite(self):
        line = pairing.join_line((self.address,), self.code, pairing.fingerprint(self.der))
        paired = pair_remote(line)
        self.assertEqual(paired.peer_der, self.der)
        self.assertEqual(paired.short_key, pairing.short_key(pairing.fingerprint(self.der)))
        self.assertEqual(paired.reply["project"], "demo")
        self.assertEqual([row["machine_id"] for row in self.store.list_machines(project="demo")],
                         [paired.reply["machine_id"]])

    def test_remote_join_cli_saves_private_credentials_and_can_bind_another_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home, first, second = (root / name for name in ("home", "first", "second"))
            for folder in (home, first, second):
                folder.mkdir(mode=0o700)
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / "config"),
                       LOCALAPPDATA=str(home / "local"), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
            exe = [sys.executable, "-B", "-m", "agent_huddle", "remote"]
            line = pairing.join_line((self.address,), self.code, pairing.fingerprint(self.der))
            result = subprocess.run([*exe, "join", "--code-stdin", "--workspace", str(first)],
                                    input=line+"\n", text=True, capture_output=True, cwd=root, env=env, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["short_key"], pairing.short_key(pairing.fingerprint(self.der)))
            record = json.loads(Path(receipt["hub_file"]).read_bytes())
            self.assertNotIn(record["credential"], result.stdout + result.stderr)
            self.assertEqual(record["pin_sha256"], pairing.fingerprint(self.der).hex())
            binding = (first / ".agent-huddle/remote.json").read_bytes()
            self.assertNotIn(record["credential"].encode(), binding)
            rebound = subprocess.run([*exe, "bind", receipt["hub_id"]], cwd=second, env=env,
                                     text=True, capture_output=True, timeout=10)
            self.assertEqual(rebound.returncode, 0, rebound.stderr)
            self.assertEqual((second / ".agent-huddle/remote.json").read_bytes(), binding)
            for args, cwd in (([], second), ([receipt["hub_id"]], root)):
                status = subprocess.run([*exe, "status", *args], cwd=cwd, env=env,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(status.returncode, 0, status.stderr)
                hello = json.loads(status.stdout)
                self.assertEqual((hello["hub_id"], hello["project"], hello["grant"]["send_allowed"]),
                                 (receipt["hub_id"], "demo", False))
                self.assertNotIn(record["credential"], status.stdout + status.stderr)
            revoked = self.store.revoke("laptop", project="demo")
            self.assertEqual(revoked["machine_id"], receipt["machine_id"])
            status = subprocess.run([*exe, "status"], cwd=first, env=env,
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(status.returncode, 2)
            self.assertIn("401", status.stderr)
            self.assertNotIn(record["credential"], status.stdout + status.stderr)

    def test_http_refusals_count_against_the_same_source_quota(self):
        for headers, status in (({"Origin": "https://example.test"}, 403),
                                ({"Content-Type": "text/plain"}, 415),
                                ({"X-Huddle-Protocol": "2"}, 400),
                                ({"Content-Length": str(MAX_FRAME + 1)}, 413),
                                ({}, 400)):
            with self.subTest(expected_status=status):
                self.assertEqual(self.request(b"{}", headers=headers)[0], status)
        self.assertEqual(self.request(b"{}", headers={"X-Forwarded-For": "192.0.2.1"})[0], 429)
        self.assertEqual(self.store.list_machines(project="demo"), [])

    def test_unknown_path_and_method_have_fixed_json_errors(self):
        self.assertEqual(self.request(b"{}", path="/elsewhere")[0], 404)
        self.assertEqual(self.request(None, method="GET")[0], 405)
