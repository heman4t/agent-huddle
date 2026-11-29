"""Behavioral tests: real processes and a temporary durable store, no app mocks."""
import concurrent.futures
import json
import os
import pathlib
from contextlib import closing
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "bridge.py"


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name) / "store"
        self.root.mkdir()
        (self.root / "config.json").write_text(json.dumps({"version": 1, "projects": {"demo": ["codex", "claude", "gemini"]}}))

    def run_cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), *args],
            capture_output=True, text=True, timeout=10,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0)
        if result.returncode != 3:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("error", json.loads(result.stderr))
        return result

    def send(self, ident="one", **overrides):
        fields = dict(project="demo", sender="codex", recipient="claude",
                      id=ident, body="hello", ttl="3600")
        fields.update(overrides)
        args = [item for key, value in fields.items() for item in ("--" + key, value)]
        return self.run_cli("send", *args)

    def test_message_survives_process_restart_and_is_recipient_scoped(self):
        self.send()
        rows = self.run_cli("inbox", "--project", "demo", "--agent", "claude")
        self.assertEqual([(r["message_id"], r["state"], r["body"]) for r in rows],
                         [("one", "queued", "hello")])
        self.assertEqual(self.run_cli("inbox", "--project", "demo", "--agent", "gemini"), [])

    def test_duplicate_retry_is_idempotent_but_changed_payload_is_rejected(self):
        first = self.send()
        self.assertEqual(self.send(), first)
        self.run_cli("send", "--project", "demo", "--sender", "codex", "--recipient",
                     "claude", "--id", "one", "--body", "changed", ok=False)
        self.assertEqual(len(self.run_cli("inbox", "--project", "demo", "--agent", "claude")), 1)

    def test_concurrent_duplicate_writers_create_one_message(self):
        self.run_cli("init")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.send(), range(8)))
        self.assertTrue(all(row["message_id"] == "one" for row in results))
        self.assertEqual(len(self.run_cli("inbox", "--project", "demo", "--agent", "claude")), 1)

    def test_unknown_project_agent_and_unsafe_ids_rejected(self):
        for project, recipient, ident in [("property", "claude", "one"),
                                           ("demo", "unknown", "one"),
                                           ("demo", "claude", "../bad")]:
            self.run_cli("send", "--project", project, "--sender", "codex", "--recipient",
                         recipient, "--id", ident, "--body", "hello", ok=False)

    def test_only_recipient_can_ack_and_transition_cannot_skip_or_regress(self):
        self.send()
        base = ["ack", "--project", "demo", "--id", "one", "--agent"]
        self.run_cli(*base, "gemini", "--state", "received", ok=False)
        self.run_cli(*base, "claude", "--state", "completed", ok=False)
        for state in ("received", "received", "running", "completed"):
            row = self.run_cli(*base, "claude", "--state", state)
            self.assertEqual(row["state"], state)
        self.run_cli(*base, "claude", "--state", "running", ok=False)
        self.assertEqual(self.run_cli("inbox", "--project", "demo", "--agent", "claude"), [])
        self.assertEqual(self.run_cli("show", "--project", "demo", "--agent", "codex",
                                      "--id", "one")["state"], "completed")
        self.run_cli("show", "--project", "demo", "--agent", "gemini", "--id", "one", ok=False)

    def test_empty_id_and_reply_to_are_validation_errors(self):
        for option in ("--id", "--reply-to"):
            with self.subTest(option=option):
                options = {"--id": "two", option: ""}
                result = self.run_cli("send", "--project", "demo", "--sender", "codex", "--recipient", "claude",
                                      "--body", "do X once", *[item for pair in options.items() for item in pair],
                                      ok=False)
                self.assertEqual(json.loads(result.stderr)["error"], "invalid message id")
        self.assertEqual(self.run_cli("inbox", "--project", "demo", "--agent", "claude"), [])

    def test_reply_must_reverse_original_participants(self):
        self.send()
        args = ["send", "--project", "demo", "--id", "reply", "--reply-to", "one",
                "--sender", "claude", "--recipient", "codex", "--body", "echo"]
        row = self.run_cli(*args)
        self.assertEqual(row["reply_to"], "one")
        self.run_cli("send", "--project", "demo", "--id", "badreply", "--reply-to", "one",
                     "--sender", "gemini", "--recipient", "codex", "--body", "echo", ok=False)

    def test_expired_message_is_visible_but_cannot_be_claimed(self):
        self.send(ttl="1")
        time.sleep(1.1)
        row = self.run_cli("inbox", "--project", "demo", "--agent", "claude")[0]
        self.assertTrue(row["expired"])
        self.run_cli("ack", "--project", "demo", "--agent", "claude", "--id", "one",
                     "--state", "received", ok=False)

    def test_queued_message_can_be_rejected_and_expired_unclaimed_body_retires(self):
        for ident in ("fresh", "reject", "recent", "ignored"):
            self.send(ident, ttl="3600" if ident == "fresh" else "1")
        time.sleep(1.1)
        for ident in ("fresh", "reject"):  # Rejection needs no claim, expired or not.
            self.assertEqual(self.run_cli("ack", "--project", "demo", "--agent", "claude",
                                          "--id", ident, "--state", "failed")["state"], "failed")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT agent, state FROM acknowledgments WHERE message_id='reject'")
                             .fetchall(), [("claude", "failed")])
            db.execute("UPDATE messages SET expires_at = ? WHERE message_id = 'ignored'",
                       (time.time() - 86401,))
        self.run_cli("init")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT message_id, state, body FROM messages WHERE state='queued'"
                                        " ORDER BY message_id").fetchall(),
                             [("ignored", "queued", ""), ("recent", "queued", "hello")])
        result = self.run_cli("send", "--project", "demo", "--sender", "codex", "--recipient",
                              "claude", "--id", "ignored", "--body", "hello", ok=False)
        self.assertIn("retired", json.loads(result.stderr)["error"])

    def test_inbox_skips_a_retired_unclaimed_tombstone_but_lists_fresh_mail(self):
        for ident in ("stale", "fresh"):
            self.send(ident)
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET expires_at = ? WHERE message_id = 'stale'", (time.time() - 86401,))
        rows = self.run_cli("inbox", "--project", "demo", "--agent", "claude")
        self.assertEqual([(r["message_id"], r["state"], r["body"]) for r in rows], [("fresh", "queued", "hello")])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT state, body FROM messages WHERE message_id='stale'").fetchone(),
                             ("queued", ""))

    def test_non_ascii_output_survives_a_non_utf8_stdout(self):
        body = "नमस्ते review 🙂"
        for encoding, ident in (("cp1252", "escaped"), ("utf-8", "readable")):
            for args in (("send", "--project", "demo", "--sender", "codex", "--recipient", "claude",
                          "--id", ident, "--body", body),
                         ("inbox", "--project", "demo", "--agent", "claude")):
                with self.subTest(encoding=encoding, command=args[0]):
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), "--root", str(self.root), *args],
                        capture_output=True, timeout=10, env={**os.environ, "PYTHONIOENCODING": encoding},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output = result.stdout.decode(encoding)
                    self.assertEqual(output.isascii(), encoding == "cp1252")
                    rows = json.loads(output)
                    self.assertIn(body, [row["body"] for row in (rows if isinstance(rows, list) else [rows])])

    def test_incompatible_existing_layout_is_refused_before_any_write(self):
        columns = ["project TEXT NOT NULL", "message_id TEXT NOT NULL", "sender TEXT NOT NULL",
                   "recipient TEXT NOT NULL", "reply_to TEXT", "body TEXT NOT NULL", "created_at REAL NOT NULL",
                   "expires_at REAL NOT NULL", "state TEXT NOT NULL", "updated_at REAL NOT NULL"]
        path = self.root / "mailbox.sqlite3"
        for name, layout in (("reordered", columns[:2] + columns[3:1:-1] + columns[4:]),
                             ("extra", columns + ["priority INTEGER DEFAULT 0"])):
            with self.subTest(layout=name):
                path.unlink(missing_ok=True)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(f"CREATE TABLE messages ({', '.join(layout)}, PRIMARY KEY (project, message_id),"
                               " FOREIGN KEY (project, reply_to) REFERENCES messages(project, message_id))")
                for args in (("send", "--project", "demo", "--sender", "codex", "--recipient", "claude",
                              "--id", "one", "--body", "hello"),
                             ("inbox", "--project", "demo", "--agent", "codex")):
                    result = self.run_cli(*args, ok=False)
                    self.assertIn("incompatible mailbox schema", json.loads(result.stderr)["error"])
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(),
                                     [("messages",), ("sqlite_autoindex_messages_1",)])
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone(), (0,))

    def test_watch_reports_message_without_claiming_it(self):
        self.send()
        notice = self.run_cli("watch", "--project", "demo", "--agent", "claude",
                              "--once", "--seconds", "1")
        self.assertEqual(notice["message_id"], "one")
        self.assertNotIn("body", notice)
        self.assertEqual(self.run_cli("show", "--project", "demo", "--agent", "claude",
                                      "--id", "one")["state"], "queued")

    def test_watch_timeout_is_not_reported_as_delivery(self):
        result = self.run_cli("watch", "--project", "demo", "--agent", "claude",
                              "--once", "--seconds", "0.05", ok=False)
        self.assertEqual(result.returncode, 3)

    def test_blank_message_and_unbounded_watch_are_rejected(self):
        self.run_cli("send", "--project", "demo", "--sender", "codex", "--recipient",
                     "claude", "--id", "empty", "--body", " ", ok=False)
        self.run_cli("watch", "--project", "demo", "--agent", "claude",
                     "--seconds", "0", ok=False)

    def test_failed_work_is_terminal_and_can_be_inspected_by_sender(self):
        self.send()
        for state in ("received", "failed"):
            self.run_cli("ack", "--project", "demo", "--agent", "claude",
                         "--id", "one", "--state", state)
        self.assertEqual(self.run_cli("show", "--project", "demo", "--agent", "codex",
                                      "--id", "one")["state"], "failed")
        self.run_cli("ack", "--project", "demo", "--agent", "claude",
                     "--id", "one", "--state", "running", ok=False)

    def test_continuous_watch_deduplicates_notices_and_never_executes_body(self):
        marker = pathlib.Path(self.tmp.name) / "must-not-exist"
        self.send(body=f"touch {marker}")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "watch", "--project",
             "demo", "--agent", "claude", "--seconds", "0.6"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertFalse(marker.exists())

    def test_nonfinite_and_excessive_durations_rejected(self):
        for seconds in ("nan", "inf", "1501", "-1"):
            self.run_cli("watch", "--project", "demo", "--agent", "claude",
                         "--seconds", seconds, ok=False)

    def test_watcher_observes_message_sent_after_start(self):
        self.run_cli("init")
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "watch", "--project",
             "demo", "--agent", "claude", "--once", "--seconds", "3"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            time.sleep(0.2)
            self.assertIsNone(process.poll())
            self.send()
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)["message_id"], "one")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    @unittest.skipIf(sys.platform == "win32", "POSIX SIGINT delivery")
    def test_interrupted_watch_reports_json_and_exits_130(self):
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "watch", "--project",
             "demo", "--agent", "claude", "--seconds", "10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not (self.root / "mailbox.sqlite3").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)  # Inside the watch loop, past interpreter startup.
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        self.assertEqual((process.returncode, stdout), (130, ""), stderr)
        self.assertEqual(json.loads(stderr), {"error": "interrupted"})

    def finish(self, ident, state="completed"):
        for step in ("received", "running", state):
            self.run_cli("ack", "--project", "demo", "--agent", "claude",
                         "--id", ident, "--state", step)

    def age(self, ident, seconds):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET updated_at = ? WHERE message_id = ?",
                       (time.time() - seconds, ident))

    def test_retention_removes_old_finished_content_and_acknowledgments(self):
        for ident, state in (("done", "completed"), ("error", "failed")):
            self.send(ident, body="temporary private message")
            self.finish(ident, state)
            self.age(ident, 86401)
        self.run_cli("init")  # Routine bridge use must perform retention.
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT body FROM messages").fetchall(),
                             [("",), ("",)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM acknowledgments").fetchone()[0], 0)
        result = self.run_cli("show", "--project", "demo", "--agent", "codex",
                              "--id", "done", ok=False)
        self.assertIn("retired", json.loads(result.stderr)["error"])

    def test_repeating_the_terminal_state_stays_harmless_after_retirement(self):
        self.send()
        self.finish("one")
        self.age("one", 86401)
        self.run_cli("init")
        base = ["ack", "--project", "demo", "--agent", "claude", "--id", "one", "--state"]
        row = self.run_cli(*base, "completed")
        self.assertEqual((row["state"], row["body"]), ("completed", ""))
        result = self.run_cli(*base, "failed", ok=False)
        self.assertIn("retired", json.loads(result.stderr)["error"])

    def test_retention_preserves_recent_finished_and_all_unfinished_work(self):
        for ident in ("recent", "queued", "received", "running"):
            self.send(ident)
        self.finish("recent")
        self.age("recent", 86300)
        for ident in ("received", "running"):
            self.run_cli("ack", "--project", "demo", "--agent", "claude",
                         "--id", ident, "--state", "received")
        self.run_cli("ack", "--project", "demo", "--agent", "claude",
                     "--id", "running", "--state", "running")
        for ident in ("queued", "received", "running"):
            self.age(ident, 172800)
        self.run_cli("init")
        for ident in ("recent", "queued", "received", "running"):
            self.assertEqual(self.run_cli("show", "--project", "demo", "--agent",
                                          "codex", "--id", ident)["body"], "hello")

    def test_retired_ids_cannot_be_replayed_and_reply_links_survive(self):
        self.send("parent")
        self.finish("parent")
        self.send("reply", sender="claude", recipient="codex", **{"reply-to": "parent"})
        self.age("parent", 86401)
        self.run_cli("init")
        result = self.run_cli("send", "--project", "demo", "--sender", "codex",
                              "--recipient", "claude", "--id", "parent", "--body",
                              "hello", ok=False)
        self.assertIn("retired", json.loads(result.stderr)["error"])
        reply = self.run_cli("show", "--project", "demo", "--agent", "codex", "--id", "reply")
        self.assertEqual(reply["reply_to"], "parent")
        self.assertEqual(reply["body"], "hello")
        self.send("later", sender="claude", recipient="codex", **{"reply-to": "parent"})
        self.run_cli("init")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE message_id='parent'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
