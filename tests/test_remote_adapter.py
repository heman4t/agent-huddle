"""Two stdio MCP clients in separate user homes communicating through a foreground, pinned loopback hub."""
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WaitTimeout
import json
from pathlib import Path
from queue import Empty, Queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

from agent_huddle.chatseat import machine_key_path
from test_adapter import _AdapterProcess, derived, private_env


class RemoteAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.owner = self.top / "owner"
        self.owner.mkdir()
        self.root = self.owner / "hub"
        self.command = [sys.executable, "-B", "-m", "agent_huddle"]
        self.hub_cli("init", "--project", "demo", "--agents", "codex", "claude-code")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = subprocess.Popen([*self.command, "--root", str(self.root), "serve", "--bind", "127.0.0.1",
                                   "--port", str(port)], cwd=self.owner, env=private_env(self.owner),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_server, server)
        ready = Queue()
        threading.Thread(target=lambda: ready.put(server.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=15)
        except Empty:
            self.fail("foreground server failed to report readiness")
        self.assertTrue(line, "foreground server stopped before readiness")
        self.assertEqual(json.loads(line)["endpoint"], f"127.0.0.1:{port}")

    @staticmethod
    def stop_server(server):
        if server.poll() is None:
            server.terminate()
        try:
            server.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.communicate(timeout=5)

    def cli(self, home, *args, line=None):
        run = subprocess.run([*self.command, *args], cwd=home, env=private_env(home),
                             text=True, capture_output=True, input=line, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def hub_cli(self, *args):
        return self.cli(self.owner, "--root", str(self.root), *args)

    def pair(self, host, *, no_send=False):
        home = self.top / host
        work = home / "checkout"
        work.mkdir(parents=True)
        invite = self.hub_cli("remote", "invite", "--project", "demo", "--name", host, "--channels", "work",
                              "--full-pin", *(["--no-send"] if no_send else []))
        paired = self.cli(home, "remote", "join", "--code-stdin", line=invite["join_line"] + "\n")
        binding = self.cli(home, "remote", "bind", paired["hub_id"], "--workspace", str(work))
        marker = json.loads(Path(binding["binding"]).read_bytes())
        self.assertEqual((marker["hub_id"], marker["project"]), (paired["hub_id"], "demo"))
        env = private_env(home)
        chat = "fixture-private-" + host + "-thread"
        if host == "claude-code":
            env.update(CLAUDE_CODE_SESSION_ID=chat, CLAUDE_PROJECT_DIR=str(work))
        return SimpleNamespace(host=host, home=home, work=work, env=env, chat=chat, invite=invite["join_line"],
                               record=json.loads(Path(paired["hub_file"]).read_bytes()),
                               meta={"threadId": chat} if host == "codex" else {})

    def start(self, peer):
        peer.proc = _AdapterProcess(self, peer.host, peer.work, peer.env)
        # Capture both stdio and stderr, including failures, after an orderly EOF.
        self.addCleanup(self.check_privacy, peer.proc, peer)

    def check_privacy(self, proc, peer):
        output, errors = proc.stop()
        transcript = (output + errors).casefold()
        bearer = peer.record["credential"]
        private = [bearer, bearer.split("_")[-1], peer.chat, peer.invite]
        path = machine_key_path(peer.env, home=peer.home)
        if path.is_file():
            key = path.read_bytes()
            private.extend((key.hex(), base64.b64encode(key).decode(), derived(key, peer.host, peer.chat)))
        for value in private:
            self.assertFalse(value.casefold() in transcript, "adapter printed a private fixture value")
        self.assertEqual(errors, "")

    def call(self, peer, tool, **args):
        value = peer.proc.call("huddle_" + tool, args, peer.meta)
        if isinstance(value, tuple):
            self.fail(f"huddle_{tool} returned an MCP tool error")
        return value

    def join(self, peer):
        info = self.call(peer, "info")
        self.assertEqual((info["project"], info["role"]), ("demo", peer.host), info.get("problem"))
        joined = self.call(peer, "join", channel="work")
        self.assertEqual((joined["identity"], joined["project"]), (peer.host + "-work", "demo"))
        self.assertEqual(self.call(peer, "info")["joined"]["identity"], peer.host + "-work")

    def test_remote_tools_exchange_mail_resume_the_same_chat_and_release_its_seat(self):
        codex, claude = self.pair("codex"), self.pair("claude-code")
        self.assertNotEqual(codex.record["machine_id"], claude.record["machine_id"])
        for peer in (codex, claude):
            self.start(peer)
            self.join(peer)
        self.assertTrue(self.call(claude, "wait", seconds=0.2)["timed_out"])
        nonce = secrets.token_hex(12)
        request = dict(recipient_role="claude-code", message_id="req", body=nonce + "\nconfirm", kind="request")
        sent = self.call(codex, "send", **request)
        self.assertEqual((sent["state"], sent["recipient"], sent["recipient_seat"]),
                         ("queued", "claude-code-work", "held"))
        codex.proc.stop()
        self.start(codex)
        self.join(codex)
        self.assertEqual(self.call(codex, "send", **request), sent)
        wait = self.call(claude, "wait", seconds=3)
        self.assertFalse(wait["timed_out"])
        self.assertEqual([m["message_id"] for m in wait["messages"]], ["req"])
        inbox = self.call(claude, "inbox")
        self.assertEqual([m["message_id"] for m in inbox["messages"]], ["req"])
        self.assertNotIn(nonce, json.dumps(inbox))
        line = self.call(claude, "read", message_id="req")
        self.assertEqual(len(line.splitlines()), 1)
        message = json.loads(line)
        self.assertEqual((message["body"], message["from_machine"]),
                         (request["body"], codex.record["machine_id"]))
        self.assertEqual(codex.proc.call("huddle_read", {"message_id": "req"}, codex.meta)[0], "error")
        for state in ("received", "running"):
            self.assertEqual(self.call(claude, "ack", message_id="req", state=state)["state"], state)
        self.call(claude, "send", recipient_role="codex", message_id="answer", body=nonce,
                  reply_to="req", complete=True)
        self.assertEqual(json.loads(self.call(codex, "read", message_id="answer"))["body"], nonce)
        self.assertEqual(json.loads(self.call(claude, "read", message_id="req"))["state"], "completed")
        self.call(codex, "send", recipient_role="claude-code", message_id="cancel", body="No longer needed")
        self.assertEqual(self.call(codex, "withdraw", message_id="cancel")["state"], "withdrawn")
        self.assertEqual(self.call(claude, "inbox")["messages"], [])
        self.call(claude, "leave")
        self.assertEqual(claude.proc.call("huddle_inbox", {}, claude.meta)[0], "error")
        seats = self.hub_cli("channels", "--project", "demo")
        self.assertEqual([row["identity"] for row in seats if row["held"]], ["codex-work"])

    def test_send_permission_and_revocation_during_an_empty_wait(self):
        reader = self.pair("codex", no_send=True)
        self.start(reader)
        self.join(reader)
        self.assertEqual(self.call(reader, "inbox")["messages"], [])
        blocked = reader.proc.call("huddle_send", {"recipient_role": "claude-code", "message_id": "blocked",
                                                   "body": "read-only grant"}, reader.meta)
        self.assertEqual(blocked[0], "error")
        self.assertEqual(self.hub_cli("inbox", "--project", "demo", "--agent", "claude-code-work"), [])
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(reader.proc.call, "huddle_wait", {"seconds": 12}, reader.meta)
            with self.assertRaises(WaitTimeout):
                waiting.result(timeout=0.5)
            revoked = self.hub_cli("remote", "revoke", reader.record["machine_id"], "--project", "demo")
            self.assertTrue(revoked["revoked"])
            self.assertEqual(waiting.result(timeout=5)[0], "error")
        self.assertEqual(reader.proc.call("huddle_inbox", {}, reader.meta)[0], "error")
