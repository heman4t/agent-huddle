"""Tests for event-driven `watch --requests-only --once` wake behavior."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_huddle import cli, mail_events, wake


class WatchRequestsOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.root = self.top / "mailbox"
        self.cfg = self.top / "cfg"
        self.cfg.mkdir(mode=0o700)
        self.state = self.top / "state"
        self.state.mkdir(mode=0o700)
        self.home = self.top / "home"
        self.home.mkdir(mode=0o700)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.cfg),
            "XDG_STATE_HOME": str(self.state),
            "LOCALAPPDATA": str(self.cfg),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        self._env_patch = mock.patch.dict(os.environ, self.env, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self.run_cli("init", "--project", "demo", "--agents", "alice", "bob", "carol")
        self.alice_session = "alice-sess-01"
        self.bob_session = "bob-sess-01"
        self.carol_session = "carol-sess-01"
        self.run_cli("join", "--project", "demo", "--agent", "alice", "--channel", "dev", "--session", self.alice_session)
        self.run_cli("join", "--project", "demo", "--agent", "bob", "--channel", "dev", "--session", self.bob_session)
        self.run_cli("join", "--project", "demo", "--agent", "carol", "--channel", "dev", "--session", self.carol_session)

    def run_cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-huddle", "--root", str(self.root), *args]), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.entrypoint()
        self.assertEqual(code, 0 if ok else 2, f"args={args} stdout={out.getvalue()!r} stderr={err.getvalue()!r}")
        return json.loads(out.getvalue() if ok else err.getvalue())

    def spawn_watch(self, *extra_args):
        return subprocess.Popen(
            [sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root), "watch", *extra_args],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def test_cli_flag_and_seat_validation(self):
        # --requests-only requires --once
        err = self.run_cli("watch", "--requests-only", "--project", "demo", "--agent", "bob-dev",
                           "--session", self.bob_session, ok=False)
        self.assertIn("--once", err["error"])

        # --session without --requests-only is refused
        err = self.run_cli("watch", "--once", "--project", "demo", "--agent", "bob-dev",
                           "--session", self.bob_session, "--seconds", "1", ok=False)
        self.assertIn("--requests-only", err["error"])

        # Missing or wrong --session for channel seat is refused immediately before waiting
        for bad_args in (
            ("watch", "--requests-only", "--once", "--project", "demo", "--agent", "bob-dev"),
            ("watch", "--requests-only", "--once", "--project", "demo", "--agent", "bob-dev", "--session", "wrong-sess"),
        ):
            with self.subTest(args=bad_args):
                err = self.run_cli(*bad_args, ok=False)
                self.assertIn("--session", err["error"])

        # Vacant seat is refused immediately
        self.run_cli("leave", "--project", "demo", "--agent", "carol", "--channel", "dev", "--session", self.carol_session)
        err = self.run_cli("watch", "--requests-only", "--once", "--project", "demo", "--agent", "carol-dev",
                           "--session", self.carol_session, ok=False)
        self.assertIn("--session", err["error"])

    def test_replacing_the_seat_before_output_preserves_the_request_for_its_successor(self):
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                     "--recipient", "bob-dev", "--id", "held", "--kind", "request", "--body", "please check")
        save = wake.WakeCursor._save

        def replace_after_reservation(cursor, mid):
            save(cursor, mid)
            if mid == "held":
                self.run_cli("leave", "--project", "demo", "--channel", "dev", "--agent", "bob",
                             "--session", self.bob_session)
                self.run_cli("join", "--project", "demo", "--channel", "dev", "--agent", "bob",
                             "--session", "successor")

        args = ("watch", "--requests-only", "--once", "--seconds", "2", "--project", "demo", "--agent", "bob-dev")
        with mock.patch.object(wake.WakeCursor, "_save", replace_after_reservation):
            self.run_cli(*args, "--session", self.bob_session, ok=False)
        self.assertIsNone(wake.WakeCursor.for_seat(self.root, "demo", "bob-dev").read())
        self.assertEqual(self.run_cli(*args, "--session", "successor")["recipient"], "bob-dev")

    def test_indefinite_wait_ignores_noise_wakes_once_per_root_request_and_never_auto_acks(self):
        # Pre-seed an earlier request from bob -> alice so alice can send a *reply* to bob later.
        self.run_cli("send", "--project", "demo", "--sender", "bob-dev", "--session", self.bob_session,
                     "--recipient", "alice-dev", "--id", "bob-root-0", "--kind", "request", "--body", "initial ask")
        # Also send an expired root request (short TTL) before watching.
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                     "--recipient", "bob-dev", "--id", "expired-req-0", "--kind", "request", "--ttl", "0.05",
                     "--body", "too late")
        time.sleep(0.08)

        # Start watcher with NO --seconds (indefinite wait).
        proc = self.spawn_watch("--requests-only", "--once", "--project", "demo", "--agent", "bob-dev",
                                "--session", self.bob_session)
        try:
            time.sleep(0.15)
            self.assertIsNone(proc.poll(), "watcher should stay blocked on empty/expired inbox")

            # Send every kind of noise: note, handoff, reply (even kind=request with reply_to), other-seat request.
            self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                         "--recipient", "bob-dev", "--id", "noise-note-1", "--kind", "note", "--body", "just fyi")
            self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                         "--recipient", "bob-dev", "--id", "noise-handoff-1", "--kind", "handoff", "--body", "handoff")
            self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                         "--recipient", "bob-dev", "--id", "noise-reply-1", "--kind", "request",
                         "--reply-to", "bob-root-0", "--body", "reply text")
            self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                         "--recipient", "carol-dev", "--id", "other-seat-req-1", "--kind", "request",
                         "--body", "for carol only")
            time.sleep(0.25)
            self.assertIsNone(proc.poll(), "watcher must remain silent and blocked on replies, noise, and other seats")

            # Now send one eligible root request with distinct sender-chosen id and body.
            secret_body = "SECRET-PAYLOAD-DO-NOT-PRINT-42"
            sender_id = "sender-chosen-id-999"
            self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                         "--recipient", "bob-dev", "--id", sender_id, "--kind", "request", "--body", secret_body)
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(stderr, "")
            lines = stdout.strip().splitlines()
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertEqual(payload["project"], "demo")
            self.assertEqual(payload["recipient"], "bob-dev")
            self.assertEqual(payload["kind"], "request")
            self.assertIn("bob-dev", payload["notice"])
            # Fixed body-free output: never leak body, sender-chosen message_id, sender, or session.
            for forbidden in (secret_body, sender_id, "alice-dev", self.bob_session):
                self.assertNotIn(forbidden, stdout)

            # No auto-ack: request remains queued in the mailbox.
            stored = self.run_cli("show", "--project", "demo", "--agent", "bob-dev", "--id", sender_id)
            self.assertEqual(stored["state"], "queued")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        # Re-arming BEFORE acking must NOT re-trigger for sender_id (one completion per request).
        rearm = self.spawn_watch("--requests-only", "--once", "--project", "demo", "--agent", "bob-dev",
                                 "--session", self.bob_session, "--seconds", "0.25")
        out2, err2 = rearm.communicate(timeout=5)
        self.assertEqual(rearm.returncode, 3, err2)
        self.assertEqual(out2, "")

        # A second distinct root request wakes cleanly once, then re-arm stays silent again.
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                     "--recipient", "bob-dev", "--id", "root-req-2", "--kind", "request", "--body", "second task")
        rearm2 = self.spawn_watch("--requests-only", "--once", "--project", "demo", "--agent", "bob-dev",
                                  "--session", self.bob_session, "--seconds", "2")
        out3, err3 = rearm2.communicate(timeout=5)
        self.assertEqual(rearm2.returncode, 0, err3)
        self.assertNotIn("root-req-2", out3)
        self.assertNotIn("second task", out3)

        rearm3 = self.spawn_watch("--requests-only", "--once", "--project", "demo", "--agent", "bob-dev",
                                  "--session", self.bob_session, "--seconds", "0.25")
        out4, err4 = rearm3.communicate(timeout=5)
        self.assertEqual(rearm3.returncode, 3, err4)
        self.assertEqual(out4, "")

    def test_seat_loss_while_waiting_exits_with_error(self):
        proc = self.spawn_watch("--requests-only", "--once", "--project", "demo", "--agent", "bob-dev",
                                "--session", self.bob_session)
        try:
            time.sleep(0.15)
            self.assertIsNone(proc.poll())
            self.run_cli("leave", "--project", "demo", "--agent", "bob", "--channel", "dev", "--session", self.bob_session)
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(stdout, "")
            self.assertIn("--session", json.loads(stderr)["error"])
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def test_no_periodic_sql_while_idle_and_contract_with_mail_changes_and_wake_cursor(self):
        events: list[str] = []
        wait_timeouts: list[float | None] = []
        select_calls = 0
        delivered_ids: list[str] = []

        class FakeMailChanges:
            def __init__(self, root: Path):
                events.append(f"arm:{Path(root)}")
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

            def wait(self, timeout=None) -> bool:
                wait_timeouts.append(timeout)
                events.append(f"wait:{timeout}")
                # First wait simulates a spurious/non-request change; second delivers a real request.
                if len(wait_timeouts) == 1:
                    return True
                return False

            def stop(self) -> None:
                events.append("stop")

            def close(self) -> None:
                self.closed = True
                events.append("close")

        class FakeCursor:
            def __init__(self):
                self.after = None

            @classmethod
            def for_seat(cls, root: Path, project: str, identity: str, environ=None):
                events.append(f"cursor:{project}:{identity}")
                return cls()

            def deliver(self, select_fn, notify_fn):
                nonlocal select_calls
                select_calls += 1
                events.append(f"select:{select_calls}")
                msg_id = select_fn(self.after)
                if msg_id is None:
                    return None
                if not notify_fn(msg_id):
                    return False
                self.after = msg_id
                delivered_ids.append(msg_id)
                return True

        def fake_next_request(db, project, identity, after):
            # Must be called inside a fresh BEGIN IMMEDIATE transaction.
            self.assertTrue(db.in_transaction)
            return "req-after-change" if select_calls >= 2 else None

        fake_changes_holder = []

        def make_changes(root):
            inst = FakeMailChanges(root)
            fake_changes_holder.append(inst)
            return inst

        with mock.patch.object(mail_events, "MailChanges", side_effect=make_changes), \
                mock.patch.object(wake, "WakeCursor", FakeCursor), \
                mock.patch.object(wake, "next_request", side_effect=fake_next_request):
            out = self.run_cli("watch", "--requests-only", "--once", "--project", "demo",
                               "--agent", "bob-dev", "--session", self.bob_session)
        self.assertEqual(out["kind"], "request")
        self.assertEqual(out["recipient"], "bob-dev")
        self.assertEqual(delivered_ids, ["req-after-change"])
        # MailChanges was armed BEFORE first select, waited indefinitely (None), and closed cleanly.
        arm_idx = next(i for i, e in enumerate(events) if e.startswith("arm:"))
        sel_idx = events.index("select:1")
        self.assertLess(arm_idx, sel_idx)
        self.assertEqual(wait_timeouts, [None])
        self.assertTrue(fake_changes_holder[0].closed)

        # Idle timed wait with real MailChanges executes select only once (zero periodic SQL).
        real_select_count = 0
        orig_next = wake.next_request

        def counting_next(*a, **kw):
            nonlocal real_select_count
            real_select_count += 1
            return orig_next(*a, **kw)

        with mock.patch.object(wake, "next_request", side_effect=counting_next):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["agent-huddle", "--root", str(self.root), "watch",
                                                 "--requests-only", "--once", "--project", "demo",
                                                 "--agent", "bob-dev", "--session", self.bob_session,
                                                 "--seconds", "0.3"]), \
                    redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli.entrypoint()
        self.assertEqual(rc, 3, err_buf.getvalue())
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(real_select_count, 1)


if __name__ == "__main__":
    unittest.main()
