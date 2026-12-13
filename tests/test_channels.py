"""Channel protocol and standalone agent-discovery regressions; no live state."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"

class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name) / "space in store"
        self.root.mkdir()
        self.config("builder", "reviewer", "artist")

    def config(self, *agents):
        (self.root / "config.json").write_text(json.dumps({"version": 1, "projects": {"demo": agents}}))

    def run_cli(self, *args):
        # --root must precede subcommands; use the source tree, independent of installed versions.
        return subprocess.run([sys.executable, "-B", "-c", "from agent_huddle.cli import entrypoint; raise SystemExit(entrypoint())",
                               "--root", str(self.root), *args], env={**os.environ, "PYTHONPATH": str(SRC)}, cwd=self.scratch.name,
                              capture_output=True, text=True, timeout=10)

    def cli(self, *args, code=0):
        run = self.run_cli(*args)
        self.assertEqual(run.returncode, code, run.stderr)
        return json.loads(run.stdout if code == 0 else run.stderr)

    def join(self, agent, channel, session, code=0, cmd="join"):
        return self.cli(cmd, "--project", "demo", "--agent", agent, "--channel", channel, "--session", session, code=code)

    def send(self, ident, sender, recipient, *extra, code=0):
        return self.cli("send", "--project", "demo", "--sender", sender, "--recipient", recipient,
                        "--id", ident, "--body", "synthetic private body", *extra, code=code)

    def test_empty_partner_seats_discoverable_and_closed_history_hidden(self):
        self.join("builder", "design", "builder-session")
        rows = self.cli("channels", "--project", "demo", "--agent", "reviewer")
        self.assertEqual([(r["identity"],r["held"],r["open"]) for r in rows], [("reviewer-design", False, 0)])
        self.send("one", "builder-design", "reviewer-design", "--session", "builder-session")
        self.join("builder", "design", "builder-session", cmd="leave")
        self.assertEqual(self.cli("channels", "--project", "demo", "--agent", "reviewer")[0]["open"], 1)
        self.join("reviewer", "design", "other")
        for state in ("received", "running", "completed"):
            self.cli("ack", "--project", "demo", "--agent", "reviewer-design", "--session", "other",
                     "--id", "one", "--state", state)
        self.join("reviewer", "design", "other", cmd="leave")
        self.assertEqual(self.cli("channels", "--project", "demo"), [])

    def test_listing_reports_held_without_printing_any_holder_session(self):
        secret = "builder-SECRET-7f3a91"  # the only proof send and ack check for this seat
        self.join("builder", "design", secret)
        run = self.run_cli("channels", "--project", "demo")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(secret, run.stdout + run.stderr)
        rows = json.loads(run.stdout)
        self.assertEqual({r["identity"]: r["held"] for r in rows},
                         {"artist-design": False, "builder-design": True, "reviewer-design": False})
        self.assertTrue(all("session" not in r for r in rows))

    def test_send_says_whether_a_session_holds_the_recipient_seat(self):
        self.join("builder", "design", "builder-session")
        vacant = self.send("one", "builder-design", "reviewer-design", "--session", "builder-session")
        self.assertEqual(vacant["recipient_seat"], "vacant")
        stored = self.cli("show", "--project", "demo", "--agent", "builder-design", "--id", "one")
        self.assertEqual({k: v for k, v in vacant.items() if k not in {"recipient_seat", "recipient_listener"}},
                         stored)  # additive only
        self.join("reviewer", "design", "reviewer-session")
        retry = self.send("one", "builder-design", "reviewer-design", "--session", "builder-session")
        self.assertEqual(retry, {**vacant, "recipient_seat": "held"})  # a retry tells the state now
        self.join("reviewer", "design", "reviewer-session", cmd="leave")
        self.assertEqual(self.send("two", "builder-design", "reviewer-design", "--session", "builder-session")
                         ["recipient_seat"], "vacant")
        # A base agent has no seat to hold: its mailbox is read without joining.
        self.assertEqual(self.send("base", "builder", "reviewer")["recipient_seat"], "not_a_seat")
        self.assertNotIn("reviewer-session", json.dumps(retry))

    def test_send_reads_the_recipient_seat_before_its_write_commits(self):
        # Output follows committed writes, so nothing after the commit may fail: a read there that finds the store
        # busy (simulated here) would report an error for a message that was stored.
        self.join("builder", "design", "builder-session")
        busy_after_commit = (
            "import sqlite3, sys\n"
            "from agent_huddle import channels, cli\n"
            "real = channels.ChannelStore.seat_holding\n"
            "def seat_holding(store, *args):\n"
            "    if not store.db.in_transaction:\n"
            "        raise sqlite3.OperationalError('database is locked')\n"
            "    return real(store, *args)\n"
            "channels.ChannelStore.seat_holding = seat_holding\n"
            "raise SystemExit(cli.entrypoint())\n")
        run = subprocess.run([sys.executable, "-B", "-c", busy_after_commit, "--root", str(self.root), "send",
                              "--project", "demo", "--sender", "builder-design", "--recipient", "reviewer-design",
                              "--id", "one", "--body", "hello", "--session", "builder-session"],
                             env={**os.environ, "PYTHONPATH": str(SRC)}, cwd=self.scratch.name,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["recipient_seat"], "vacant")

    def test_reply_complete_needs_the_recipient_seat_session(self):
        self.join("builder", "design", "builder-session")
        self.join("reviewer", "design", "reviewer-session")
        self.send("ask", "builder-design", "reviewer-design", "--session", "builder-session")
        for session in ([], ["--session", "builder-session"]):
            self.send("answer", "reviewer-design", "builder-design", "--reply-to", "ask", "--complete", *session, code=2)
        ask = self.cli("show", "--project", "demo", "--agent", "builder-design", "--id", "ask")
        self.assertEqual(ask["state"], "queued")
        self.send("answer", "reviewer-design", "builder-design", "--reply-to", "ask", "--complete",
                  "--session", "reviewer-session")
        ask = self.cli("show", "--project", "demo", "--agent", "builder-design", "--id", "ask")
        self.assertEqual(ask["state"], "completed")

    def test_dynamic_seats_bind_writes_to_session_and_isolate_channels(self):
        self.join("builder", "topic-1", "a")
        self.join("builder", "topic-1", "a")
        self.join("builder", "topic-1", "other", code=2)
        self.join("reviewer", "topic-2", "a", code=2)
        self.join("builder", "topic-1", "wrong", cmd="leave", code=2)
        self.send("one", "builder-topic-1", "reviewer-topic-1", code=2)
        self.send("one", "builder-topic-1", "reviewer-topic-1", "--session", "other", code=2)
        self.send("one", "builder-topic-1", "reviewer-topic-1", "--session", "a")
        self.send("cross", "builder-topic-1", "reviewer-topic-2", "--session", "a", code=2)
        self.send("cross", "builder", "reviewer-topic-1", code=2)
        self.join("reviewer", "topic-1", "b")
        for session in ([], ["--session", "a"]):
            self.cli("ack", "--project", "demo", "--agent", "reviewer-topic-1", "--id", "one",
                     "--state", "received", *session, code=2)
        self.send("reply", "reviewer-topic-1", "builder-topic-1", "--reply-to", "one", "--session", "b")
        self.assertNotIn("synthetic private body", json.dumps(self.cli("channels", "--project", "demo")))
        self.join("builder", "topic-1", "a", cmd="leave")
        self.join("builder", "topic-2", "a")
        self.send("stale", "builder-topic-1", "reviewer-topic-1", "--session", "a", code=2)

    def test_composed_identity_never_aliases_another_seat(self):
        self.config("engine", "engine-x", "reader")
        self.join("engine", "x", "a", code=2)           # exact configured base
        self.join("engine", "x-review", "a", code=2)    # two decompositions
        self.join("engine-x", "review", "b", code=2)
        self.send("ambiguous", "engine-x-review", "reader-review", "--session", "a", code=2)
        self.send("v1", "engine-x", "reader")           # existing base route still works

    def test_roster_edit_colliding_with_a_live_seat_neither_bricks_nor_aliases_it(self):
        self.join("builder", "design", "s1")
        self.join("reviewer", "design", "s2")
        self.send("w1", "builder-design", "reviewer-design", "--session", "s1")
        self.config("builder", "reviewer", "artist", "reviewer-design")  # new base named like a held seat
        self.assertEqual(self.cli("channels", "--project", "demo", "--agent", "builder"), [])
        run = subprocess.run([sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root), "channels",
                              "--project", "demo"], env={**os.environ, "PYTHONPATH": str(SRC)},
                             cwd=self.scratch.name, capture_output=True, text=True, timeout=10)
        self.assertEqual((run.returncode, json.loads(run.stdout)), (0, []), run.stderr)
        self.assertIn("design", json.loads(run.stderr)["warning"])
        for state in ("received", "failed"):  # the new base has no session for the held seat's mail
            self.cli("ack", "--project", "demo", "--agent", "reviewer-design", "--id", "w1", "--state", state, code=2)
        self.send("w2", "reviewer-design", "artist", code=2)  # nor may it send as the held seat
        self.assertEqual(self.cli("ack", "--project", "demo", "--agent", "reviewer-design", "--session", "s2",
                                  "--id", "w1", "--state", "received")["state"], "received")  # the holder still may
        self.assertEqual(self.join("builder", "design", "s1", cmd="leave"), {"identity": "builder-design", "left": True})
        self.join("builder", "design", "s1", cmd="leave", code=2)

    def test_base_mail_from_a_role_removed_from_the_roster_can_still_be_acknowledged(self):
        self.config("codex", "codex-x", "claude")
        for ident in ("m1", "m2"):
            self.send(ident, "codex-x", "claude")
        self.config("codex", "claude")  # codex-x now reads like a seat of codex, but nobody holds it
        for ident, state in (("m1", "received"), ("m2", "failed")):
            self.assertEqual(self.cli("ack", "--project", "demo", "--agent", "claude", "--id", ident,
                                      "--state", state)["state"], state)

    def test_offline_prompt_and_capabilities_do_not_open_the_mailbox(self):
        result = self.cli("prompt", "--project", "demo", "--channel", "relay", "--agent", "reviewer")
        self.assertIn("reviewer", result["prompt"])
        # The resolved root, as JSON writes it: Windows expands a short temp name, and JSON doubles each backslash.
        self.assertIn(json.dumps(str(self.root.resolve())), result["prompt"])
        self.assertIn("session", result["prompt"])
        # A request refuses ack completed, so the prompt says how one is answered instead.
        self.assertIn("answer a request with send --reply-to ID --complete", result["prompt"].split("\n", 1)[0])
        join = result["commands"]["reviewer"]["join"]
        self.assertEqual(join, [sys.executable, "-I", "-m", "agent_huddle", "--root", str(self.root.resolve()),
                                "join", "--project", "demo", "--agent", "reviewer", "--channel", "relay",
                                "--session", "YOUR_REAL_SESSION_ID"])
        self.assertEqual(json.loads(result["prompt"].split("\n", 1)[1]), result["commands"])
        target = Path(self.scratch.name) / "prompts"
        info = self.cli("prompt", "--project", "demo", "--channel", "relay", "--out", str(target))
        self.assertTrue(Path(info["path"]).is_file())
        self.cli("prompt", "--project", "demo", "--channel", "relay", "--out", str(target), code=2)
        self.cli("prompt", "--project", "demo", "--channel", "../unsafe", code=2)
        self.assertFalse((self.root / "mailbox.sqlite3").exists())
        (self.root / "config.json").unlink()
        caps = self.cli("capabilities")
        self.assertIn("join",caps["commands"])
        self.assertIn("doctor",caps["commands"])
        # The adapter needs no extra: the core alone serves it, over stdio.
        self.assertEqual(caps["optional_interfaces"]["mcp_adapter"],
                         {"extra": None, "command": "agent-huddle mcp", "transports": ["stdio"]})
        self.assertIn("mcp", caps["commands"])
        self.assertFalse((self.root / "mailbox.sqlite3").exists())

    def test_cross_channel_legacy_thread_cannot_be_extended(self):
        self.cli("init")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       ("demo","old","builder-first","reviewer",None,"ancient", 0.0, 1.0,"completed", 0.0,"handoff"))
        self.send("new", "reviewer", "builder-first", "--reply-to", "old", code=2)

if __name__ == "__main__":
    unittest.main()
