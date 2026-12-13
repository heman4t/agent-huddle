"""Tests for event-driven `watch --requests-only --once` wake behavior."""
from __future__ import annotations

from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_huddle import cli, codex_wake, leases, mail_events, wake


class WatchRequestsOnlyTests(unittest.TestCase):
    thread = "11111111-1111-4111-8111-111111111111"
    other = "22222222-2222-4222-8222-222222222222"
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
            **{key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ},
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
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

    def codex_args(self, thread=None):
        return ["watch", "--requests-only", "--codex-thread", thread or self.thread,
                "--project", "demo", "--agent", "bob-dev", "--session", self.bob_session]

    def listen(self, *args):
        with mock.patch.object(sys, "argv", ["agent-huddle", "--root", str(self.root), *args]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.entrypoint()

    def add_mail(self, mid, kind="request", reply=None):
        now = time.time()
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3", timeout=0.3)) as db, db:
            db.execute("INSERT INTO messages VALUES('demo',?,'alice-dev','bob-dev',?,'private',?,?,'queued',?,?)",
                       (mid, reply, now, now + 3600, now, kind))

    def test_native_target_requires_explicit_held_seat_session_and_canonical_thread(self):
        for args in (self.codex_args() + ["--once"], self.codex_args()[:-2], self.codex_args()[:-1] + ["wrong"],
                     self.codex_args("bad"), [x for x in self.codex_args() if x != "--requests-only"],
                     [x if x != "bob-dev" else "bob" for x in self.codex_args()]):
            with self.subTest(args=args):
                self.assertEqual(self.listen(*args), 2)

    def test_continuous_native_route_skips_backlog_and_replies_and_queues_only_the_explicit_chat(self):
        self.add_mail("before-enrollment")
        queued = []

        def ready(_):
            self.add_mail("a-note", kind="note")
            self.add_mail("a-reply", reply="before-enrollment")
            self.add_mail("a-request")

        def host(endpoint, target):
            queued.append(target)
            # A provider callback must not hold SQLite's writer lock.
            if len(queued) == 1:
                self.add_mail("another-request")
            return True

        with mock.patch.object(cli, "emit", side_effect=ready), mock.patch.object(codex_wake, "notify", side_effect=host):
            self.assertEqual(self.listen(*self.codex_args(), "--seconds", "0.15"), 0)
        self.assertEqual(queued, [self.thread, self.thread])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT DISTINCT state FROM messages").fetchall(), [("queued",)])

    def test_empty_first_enrollment_is_durable_and_a_restart_recovers_offline_requests(self):
        with mock.patch.object(codex_wake, "notify", return_value=True) as host:
            args = self.codex_args() + ["--seconds", "0.05"]
            self.assertEqual(self.listen(*args), 3)
            self.add_mail("while-offline")
            self.assertEqual(self.listen(*args), 0)
            self.assertEqual(self.listen(*args), 3)
            self.assertEqual(host.call_args.args[-1], self.thread)
            host.assert_called_once()

    def test_a_live_receiver_refuses_duplicate_starts_even_when_the_other_thread_differs(self):
        refused = []

        def ready(_):
            for thread in (self.thread, self.other):
                result = self.run_cli(*self.codex_args(thread), "--seconds", "0.05", ok=False)
                refused.append(result["error"])

        with mock.patch.object(cli, "emit", side_effect=ready):
            self.assertEqual(self.listen(*self.codex_args(), "--seconds", "0.1"), 3)
        self.assertTrue(all("already listening" in problem for problem in refused))
        self.assertEqual(len(refused), 2)

    def test_native_enrollment_includes_a_concurrent_writer_and_does_not_retire_existing_mail(self):
        self.add_mail("historical")
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("UPDATE messages SET expires_at=1 WHERE message_id='historical'")
        save = wake.WakeCursor._save
        writing = threading.Event()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor() as pool:
            def sender():
                writing.set()
                self.add_mail("during-enrollment")

            def save_marker(cursor, value):
                if cursor.path.suffix == ".enrolled":
                    sent = pool.submit(sender)
                    self.assertTrue(writing.wait(1))
                    self.assertFalse(sent.done())
                save(cursor, value)

            with mock.patch.object(wake.WakeCursor, "_save", save_marker), \
                    mock.patch.object(codex_wake, "notify", return_value=True) as host:
                self.assertEqual(self.listen(*self.codex_args(), "--seconds", "0.3"), 0)
                host.assert_called_once()
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT body,state FROM messages WHERE message_id='historical'").fetchone(),
                             ("private", "queued"))

    def test_native_refusal_retries_and_an_uncertain_dispatch_never_replays(self):
        args = self.codex_args() + ["--seconds", "0.08"]
        self.assertEqual(self.listen(*args), 3)
        self.add_mail("deferred")
        with mock.patch.object(codex_wake, "notify", return_value=False) as host:
            self.assertEqual(self.listen(*args), 3)
            host.assert_called_once()
        self.assertIsNone(wake.WakeCursor.for_seat(self.root, "demo", "bob-dev").read())
        with mock.patch.object(codex_wake, "notify", side_effect=TimeoutError) as host:
            self.assertEqual(self.listen(*args), 0)
            self.assertEqual(self.listen(*args), 3)
            host.assert_called_once()

    def test_short_native_watch_can_dispatch_an_ambiguous_whole_second_write(self):
        # A commit after the initial scan leaves the file size and whole-second timestamp unchanged.
        # Keep the OS wait deterministic and the mailbox real.
        now = 0.0
        sent = False

        def wait(timeout):
            nonlocal now, sent
            if not sent:
                self.add_mail("same-tick")
                sent = True
                return True
            now += timeout
            return False

        stamp = time.time_ns() // 10**9 * 10**9
        files = [("mailbox.sqlite3", 1, 1, 4096, stamp)]
        with mock.patch.object(time, "monotonic", lambda: now), \
                mock.patch.object(mail_events.MailChanges, "_files", return_value=files), \
                mail_events.MailChanges(self.root) as changes, \
                mock.patch.object(mail_events, "MailChanges", return_value=changes), \
                mock.patch.object(codex_wake, "notify", return_value=True) as host:
            changes._wait = wait
            self.assertEqual(self.listen(*self.codex_args(), "--seconds", "0.25"), 0)
        host.assert_called_once()

    def test_native_retry_waits_only_for_stop_even_with_mail_pending(self):
        attempts = []

        def host(endpoint, target):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                self.add_mail("pending", kind="note")
                return False
            return True

        def wait_for_mail(timeout):
            # Simulate a busy mailbox. A retry must not keep draining changes while backing off.
            self.assertEqual(len(attempts), 2, "waited for mail during the retry delay")
            return False  # End the ordinary idle wait after a successful retry.

        with mock.patch.object(cli, "emit", side_effect=lambda _: self.add_mail("retry")), \
                mock.patch.object(codex_wake, "notify", side_effect=host), \
                mock.patch.object(mail_events.MailChanges, "wait", side_effect=wait_for_mail):
            self.assertEqual(self.listen(*self.codex_args(), "--seconds", "10"), 0)
        self.assertEqual(len(attempts), 2)
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.98)
        self.assertEqual(wake.WakeCursor.for_seat(self.root, "demo", "bob-dev").read(), "retry")

    def send_request(self, mid):
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", self.alice_session,
                     "--recipient", "bob-dev", "--id", mid, "--kind", "request", "--body", "please check")

    @staticmethod
    def once_listening(action):
        """An emit that runs action once, when the receiver reports listening; commands it runs still print."""
        emit = cli.emit

        def hook(value):
            emit(value)
            if value.get("status") == "listening":
                action()

        return hook

    def test_native_lock_miss_retries_without_the_provider_backoff(self):
        # A --once listener on the same seat holds the cursor lock while it delivers. The miss never reached the
        # provider, so it must not cost this receiver the provider's backoff.
        cursor = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev")
        released, queued, timers = [], [], []

        def hold_the_lock():
            holder = leases.Lease.try_acquire(cursor.path.with_suffix(".lock"))
            self.assertIsNotNone(holder)
            self.send_request("blocked")

            def release():
                released.append(time.monotonic())
                holder.close()

            timers.append(threading.Timer(0.15, release))
            timers[0].start()

        def host(endpoint, target):
            queued.append(time.monotonic())
            return True

        try:
            with mock.patch.object(cli, "emit", side_effect=self.once_listening(hold_the_lock)), \
                    mock.patch.object(codex_wake, "notify", side_effect=host):
                self.assertEqual(self.listen(*self.codex_args(), "--seconds", "1.5"), 0)
        finally:
            for timer in timers:
                timer.join(5)
        self.assertEqual(len(queued), 1)
        self.assertLess(queued[0] - released[0], 0.5, "a lock miss waited out the provider backoff")
        self.assertEqual(cursor.read(), "blocked")

    def test_native_request_withdrawn_during_its_reservation_does_not_delay_the_next(self):
        # The final check refuses a request withdrawn while its reservation was being saved. That refusal never
        # reached the provider, so the next request must not wait out the provider's backoff.
        cursor = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev")
        withdrawn, queued = [], []
        save = wake.WakeCursor._save

        def withdraw_after_reservation(reserving, mid):
            save(reserving, mid)
            if mid == "first" and not withdrawn:
                self.run_cli("withdraw", "--project", "demo", "--agent", "alice-dev", "--id", "first",
                             "--session", self.alice_session)
                withdrawn.append(time.monotonic())
                self.send_request("second")

        def host(endpoint, target):
            queued.append(time.monotonic())
            return True

        with mock.patch.object(cli, "emit", side_effect=self.once_listening(lambda: self.send_request("first"))), \
                mock.patch.object(wake.WakeCursor, "_save", withdraw_after_reservation), \
                mock.patch.object(codex_wake, "notify", side_effect=host):
            self.assertEqual(self.listen(*self.codex_args(), "--seconds", "1.5"), 0)
        self.assertEqual(len(queued), 1, "the withdrawn request reached the provider")
        self.assertLess(queued[0] - withdrawn[0], 0.5, "a withdrawn request's refusal waited out the provider backoff")
        self.assertEqual(cursor.read(), "second")

    def test_native_release_after_reservation_restores_the_cursor_without_dispatching(self):
        args = self.codex_args() + ["--seconds", "0.08"]
        self.assertEqual(self.listen(*args), 3)
        self.add_mail("pending")
        save = wake.WakeCursor._save

        def release(cursor, value):
            save(cursor, value)
            if value == "pending":
                with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
                    db.execute("DELETE FROM seats WHERE project='demo' AND identity='bob-dev'")

        with mock.patch.object(wake.WakeCursor, "_save", release), mock.patch.object(codex_wake, "notify") as host:
            self.assertEqual(self.listen(*args), 2)
            host.assert_not_called()
        self.assertIsNone(wake.WakeCursor.for_seat(self.root, "demo", "bob-dev").read())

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

            @contextmanager
            def armed(self, cancel=None):
                events.append("armed")
                yield
                events.append("unarmed")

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

        def fake_next_request(db, project, identity, after, *, since=None):
            # Must be called inside a fresh BEGIN IMMEDIATE transaction.
            self.assertTrue(db.in_transaction)
            self.assertIsNone(since)  # Generic --once still includes eligible historical requests.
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
        # The listener lease is held from after the subscription until after the last select, and released
        # before the subscription closes.
        self.assertLess(arm_idx, events.index("armed"))
        self.assertLess(events.index("armed"), sel_idx)
        self.assertLess(events.index(f"select:{select_calls}"), events.index("unarmed"))
        self.assertLess(events.index("unarmed"), events.index("close"))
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
