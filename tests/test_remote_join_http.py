"""Exercise remote seat claims against a foreground hub and inspect the same seats with the local CLI."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
from queue import Empty, Queue
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

from agent_huddle import tlspin
from agent_huddle.chatseat import ChatSeat
from agent_huddle.clientconf import save_pairing
from agent_huddle.remote import pair_remote, remote_join


class RemoteJoinHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "mailbox"
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        XDG_CONFIG_HOME=str(self.home / "config"), LOCALAPPDATA=str(self.home / "local"),
                        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        self.command = [sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root)]
        self.cli("init", "--project", "demo", "--agents", "builder", "reviewer")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        hub = subprocess.Popen([*self.command, "serve", "--bind", "127.0.0.1", "--port", str(self.port)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home, env=self.env, text=True)
        self.addCleanup(self.stop, hub)
        ready = Queue()
        threading.Thread(target=lambda: ready.put(hub.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=15)
        except Empty:
            self.fail("foreground hub did not report readiness")
        self.assertTrue(line, "foreground hub exited before reporting readiness")
        self.assertEqual(json.loads(line)["endpoint"], f"127.0.0.1:{self.port}")

    @staticmethod
    def stop(hub):
        if hub.poll() is None:
            hub.terminate()
        try:
            hub.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            hub.kill()
            hub.communicate(timeout=5)

    def cli(self, *args):
        result = subprocess.run([*self.command, *args], cwd=self.home, env=self.env, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def pair(self, name):
        invite = self.cli("remote", "invite", "--project", "demo", "--name", name, "--roles", "builder",
                          "--channels", "work,triage", "--full-pin")
        return pair_remote(invite["join_line"])

    def join(self, client, body, *, authenticated=True):
        headers = {"X-Huddle-Protocol": "1", "Content-Type": "application/json"}
        context = tlspin.pinned_context(client.peer_der)
        with closing(HTTPSConnection("127.0.0.1", self.port, context=context, timeout=10)) as conn:
            conn.auto_open = 0
            conn.connect()
            tlspin.check_pin(conn.sock, client.peer_der)
            if authenticated:
                headers["Authorization"] = "Bearer " + client.reply["credential"]
            conn.request("POST", "/v1/join", body=json.dumps(body).encode(), headers=headers)
            with closing(conn.getresponse()) as response:
                return response.status, json.loads(response.read())

    def held(self):
        return {row["identity"] for row in self.cli("channels", "--project", "demo") if row["held"]}

    def test_pinned_client_claims_and_resumes_a_granted_seat_from_a_saved_pairing(self):
        client_home = self.home / "client"
        client_home.mkdir(mode=0o700)
        receipt = save_pairing(self.pair("desk"), home=client_home)
        chat = ChatSeat(host="codex", machine_key=os.urandom(32))
        key = chat.resolve({"threadId": "fixture-thread"}).key
        args = dict(role="builder", key=key, home=client_home, expected_project="demo")
        first = remote_join(receipt["hub_id"], routes=["triage"], **args)
        self.assertEqual((first["identity"], first["selection"]), ("builder-triage", "route"))
        second = remote_join(receipt["hub_id"], **args)
        self.assertEqual((second["status"], second["selection"]), ("already_joined", "existing"))
        self.assertEqual(self.held(), {"builder-triage"})
        self.cli("remote", "revoke", "desk", "--project", "demo")
        with self.assertRaisesRegex(ValueError, "401"):
            remote_join(receipt["hub_id"], **args)
        self.assertFalse(self.held())

    def test_join_requires_a_valid_envelope_a_credential_and_a_granted_role_and_channel(self):
        client = self.pair("laptop")
        body = {"role": "builder", "key": "m1-" + "A" * 26, "channel": "work"}
        with self.subTest(case="missing bearer"):
            self.assertEqual(self.join(client, body, authenticated=False)[0], 401)
        for payload in ({"role": "builder"}, {**body, "key": "m1-short"}, {**body, "unexpected": True}):
            with self.subTest(payload=payload):
                self.assertEqual(self.join(client, payload)[0], 400)
        for change in ({"role": "reviewer"}, {"channel": "other"}, {"routes": ["other"]}):
            with self.subTest(change=change):
                self.assertEqual(self.join(client, {**body, **change})[0], 403)
        self.assertEqual(self.held(), set())

    def test_two_paired_machines_racing_for_one_seat_have_one_winner_and_revoke_releases_only_its_seat(self):
        clients = [self.pair("first"), self.pair("second")]
        self.assertNotEqual(clients[0].reply["machine_id"], clients[1].reply["machine_id"])
        # Identical chat keys on separately paired machines must still represent different holders.
        body = {"role": "builder", "key": "m1-" + "A" * 26, "channel": "work"}
        start = threading.Barrier(2, timeout=10)

        def claim(client):
            start.wait()
            return self.join(client, body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, clients))
        statuses = [status for status, _ in results]
        self.assertCountEqual(statuses, [200, 409])
        winner, other = clients[statuses.index(200)], clients[statuses.index(409)]
        receipt = results[statuses.index(200)][1]
        for private in (body["key"], winner.reply["credential"], str(self.root)):
            self.assertFalse(private in json.dumps(receipt), "receipt includes private data")
        self.assertEqual(receipt, {"project": "demo", "agent": "builder", "channel": "work",
                                   "identity": "builder-work", "status": "joined", "selection": "explicit"})

        status, again = self.join(winner, body)
        self.assertEqual((status, again["identity"], again["selection"]), (200, "builder-work", "existing"))
        self.assertEqual(self.join(other, body)[0], 409)
        status, routed = self.join(other, {"role": "builder", "key": body["key"], "routes": ["triage"]})
        self.assertEqual((status, routed["identity"], routed["selection"]), (200, "builder-triage", "route"))
        self.assertEqual(self.held(), {"builder-work", "builder-triage"})
        revoked = self.cli("remote", "revoke", winner.reply["machine_id"], "--project", "demo")
        self.assertTrue(revoked["revoked"])
        self.assertEqual(self.join(winner, body)[0], 401)
        self.assertEqual(self.held(), {"builder-triage"})
        self.assertEqual(self.join(other, {**body, "key": "m1-" + "B" * 26})[0], 200)
        self.assertEqual(self.held(), {"builder-work", "builder-triage"})
