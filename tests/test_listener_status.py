"""Tests for the local listener lease: whether a request listener is armed for a seat on this machine.

wake.listener_status(root, project, identity) answers "armed", "unarmed" or "unknown" without touching the
mailbox. Every listener holds a shared OS lock while it waits; a probe tries an exclusive lock without waiting.
The OS frees the lock however a listener ends, so a crashed listener never reads as armed.
"""
from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_huddle import cli, wake

THREAD = "11111111-1111-4111-8111-111111111111"


class SeatCase(unittest.TestCase):
    """Two seats in a throwaway mailbox, a private HOME, and helpers to start and probe listeners."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: a killed grandchild exits late
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.root = self.top / "mailbox"
        for name in ("cfg", "state", "home"):
            (self.top / name).mkdir(mode=0o700)
        self.env = {
            **{key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ},
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.top / "home"),
            "USERPROFILE": str(self.top / "home"),
            "XDG_CONFIG_HOME": str(self.top / "cfg"),
            "XDG_STATE_HOME": str(self.top / "state"),
            "LOCALAPPDATA": str(self.top / "cfg"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        patch = mock.patch.dict(os.environ, self.env, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        self.run_cli("init", "--project", "demo", "--agents", "alice", "bob")
        self.run_cli("join", "--project", "demo", "--agent", "alice", "--channel", "dev", "--session", "alice-s")
        self.run_cli("join", "--project", "demo", "--agent", "bob", "--channel", "dev", "--session", "bob-s")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-huddle", "--root", str(self.root), *args]), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.entrypoint()
        self.assertEqual(code, 0, f"args={args} stdout={out.getvalue()!r} stderr={err.getvalue()!r}")
        return json.loads(out.getvalue())

    def status(self, identity="bob-dev"):
        return wake.listener_status(self.root, "demo", identity, environ=self.env)

    def watch_argv(self, *extra):
        return [sys.executable, "-B", "-m", "agent_huddle", "--root", str(self.root), "watch", "--requests-only",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", *extra]

    def spawn(self, *extra):
        proc = subprocess.Popen(self.watch_argv(*(extra or ("--once",))), env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                stream.close()

        self.addCleanup(cleanup)
        return proc

    def until(self, expected, identity="bob-dev", seconds=5.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.status(identity) == expected:
                return
            time.sleep(0.02)
        self.fail(f"status of {identity} never became {expected!r}; it is {self.status(identity)!r}")

    def mailbox_files(self):
        found = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file():
                info = path.stat()
                found[str(path.relative_to(self.root))] = (info.st_size, info.st_mtime_ns)
        return found


class ListenerStatusTests(SeatCase):
    def test_a_watch_with_the_wrong_session_never_reads_armed_even_while_the_cursor_is_busy(self):
        from agent_huddle.leases import Lease
        cursor = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env)
        cursor.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        busy = Lease.try_acquire(cursor.path.with_suffix(".lock"))  # another watcher is mid-delivery
        self.addCleanup(busy.close)
        argv = self.watch_argv("--once")
        argv[argv.index("bob-s")] = "not-bob"
        proc = subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=5),
                                 proc.stdout.close(), proc.stderr.close()))
        seen = set()
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            seen.add(self.status())
            time.sleep(0.005)
        self.assertEqual(proc.wait(timeout=5), 2)
        self.assertIn("session", json.loads(proc.stderr.read())["error"])
        self.assertNotIn("armed", seen)

    def test_unarmed_without_a_listener_and_the_probe_creates_nothing(self):
        before = self.mailbox_files()
        self.assertEqual(self.status(), "unarmed")
        self.assertEqual(self.status("alice-dev"), "unarmed")
        self.assertEqual(self.mailbox_files(), before)
        self.assertFalse((self.top / "cfg" / "agent-huddle" / "wake").exists(), "a probe must not create state")

    def test_a_paired_hub_seat_is_unknown(self):
        self.assertEqual(wake.listener_status("hub-0123456789abcdef", "demo", "bob-dev", environ=self.env),
                         "unknown")

    def test_armed_while_a_watch_waits_and_unarmed_at_once_after_sigkill(self):
        proc = self.spawn()
        self.until("armed")
        self.assertEqual(self.status("alice-dev"), "unarmed", "the lease belongs to one seat")
        proc.kill()
        proc.wait(timeout=5)
        self.assertEqual(self.status(), "unarmed", "the OS frees the lock of a killed listener")

    def test_the_lease_lives_beside_the_wake_cursor_outside_the_mailbox_root(self):
        self.spawn()
        self.until("armed")
        cursor = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env)
        armed = cursor.path.with_suffix(".armed")
        self.assertTrue(armed.is_file())
        self.assertNotIn(self.root, armed.parents)
        if os.name != "nt":
            self.assertEqual(armed.stat().st_mode & 0o777, 0o600)
            self.assertEqual(armed.parent.stat().st_mode & 0o777, 0o700)

    def test_probing_while_armed_writes_nothing_to_the_mailbox(self):
        self.spawn()
        self.until("armed")
        before = self.mailbox_files()
        for _ in range(50):
            self.assertEqual(self.status(), "armed")
        self.assertEqual(self.mailbox_files(), before)

    def test_a_probe_in_a_tight_loop_never_makes_an_arming_listener_refuse(self):
        stop = threading.Event()
        seen = []

        def hammer():
            while not stop.is_set():
                seen.append(self.status())

        probers = [threading.Thread(target=hammer, daemon=True) for _ in range(3)]
        for prober in probers:
            prober.start()
        try:
            for _ in range(5):
                proc = self.spawn()
                self.until("armed")
                time.sleep(0.1)
                self.assertIsNone(proc.poll(), proc.stderr.read() if proc.poll() is not None else "")
                proc.terminate()
                proc.wait(timeout=5)
                self.assertEqual(proc.stderr.read(), "")
        finally:
            stop.set()
            for prober in probers:
                prober.join(5)
        self.assertTrue(seen)
        self.assertTrue(set(seen) <= {"armed", "unarmed", "unknown"}, set(seen))

    def test_overlapping_probes_of_a_seat_with_no_listener_never_read_armed(self):
        # One probe holding the exclusive lock must not look like a listener to another probe.
        proc = self.spawn()
        self.until("armed")
        proc.kill()
        proc.wait(timeout=5)
        stop = threading.Event()
        seen = []

        def hammer():
            while not stop.is_set():
                seen.append(self.status())

        probers = [threading.Thread(target=hammer, daemon=True) for _ in range(4)]
        for prober in probers:
            prober.start()
        time.sleep(0.5)
        stop.set()
        for prober in probers:
            prober.join(5)
        self.assertIn("unarmed", seen)
        self.assertNotIn("armed", seen)
        self.assertTrue(set(seen) <= {"unarmed", "unknown"}, set(seen))

    def stuck_probe(self):
        """A process that took the probe gate and the exclusive lock and then stopped, as a frozen probe would."""
        armed = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env).armed_path
        script = ("import sys\nfrom pathlib import Path\nfrom agent_huddle import leases\n"
                  f"armed = Path({str(armed)!r})\n"
                  "gate = leases.Lease.try_acquire(armed.with_suffix('.probe'))\n"
                  "fd = leases._open_lock(armed)\n"
                  "assert gate is not None and leases._try_exclusive(fd)\n"
                  "print('held', flush=True)\nsys.stdin.read()\n")
        holder = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def cleanup():
            if holder.poll() is None:
                holder.kill()
            holder.wait(timeout=5)
            for stream in (holder.stdin, holder.stdout, holder.stderr):
                stream.close()

        self.addCleanup(cleanup)
        self.assertEqual(holder.stdout.readline().strip(), "held", holder.stderr.read() if holder.poll() else "")
        return holder

    def test_a_stuck_probe_reads_unknown_and_cannot_hang_a_listener_start(self):
        proc = self.spawn()
        self.until("armed")
        proc.kill()
        proc.wait(timeout=5)
        holder = self.stuck_probe()
        self.assertEqual(self.status(), "unknown", "the gate is taken, so another probe cannot tell")
        started = time.monotonic()
        refused = self.spawn()
        out, err = refused.communicate(timeout=10)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(refused.returncode, 2, err)
        self.assertEqual(out, "")
        self.assertIn("listener lease", json.loads(err)["error"])
        holder.stdin.close()
        holder.wait(timeout=5)
        self.spawn()
        self.until("armed")

    def test_a_watch_starting_while_a_probe_briefly_holds_the_lease_waits_and_then_arms(self):
        from agent_huddle import leases
        path = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env).armed_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        probe = leases._open_lock(path)  # a probe's exclusive instant, stretched to 0.3 s
        self.assertTrue(leases._try_exclusive(probe))
        proc = self.spawn("--once", "--seconds", "5")
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "the watch refused instead of waiting for the probe")
        os.close(probe)
        self.until("armed")
        proc.kill()
        _, err = proc.communicate(timeout=5)
        self.assertEqual(err, "")

    def test_a_listener_stopped_while_a_probe_holds_the_lease_gives_up_at_once(self):
        from agent_huddle import leases
        path = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env).armed_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        probe = leases._open_lock(path)  # a probe stuck holding the exclusive lock
        self.addCleanup(os.close, probe)
        self.assertTrue(leases._try_exclusive(probe))
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(leases.ListenerLeaseCancelled):
            leases.ListenerLease.hold(path, cancel=cancel)
        self.assertLess(time.monotonic() - started, 0.5, "the stopped listener kept retrying")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_lease_state_the_probe_may_not_trust_reads_unknown(self):
        self.spawn()
        self.until("armed")
        wake_dir = wake.WakeCursor.for_seat(self.root, "demo", "bob-dev", environ=self.env).path.parent
        wake_dir.chmod(0o777)
        self.addCleanup(wake_dir.chmod, 0o700)
        self.assertEqual(self.status(), "unknown")

    def test_two_listeners_on_one_seat_both_run_and_it_stays_armed_until_both_exit(self):
        first, second = self.spawn(), self.spawn()
        self.until("armed")
        time.sleep(0.2)
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())
        first.kill()
        first.wait(timeout=5)
        self.assertEqual(self.status(), "armed")
        second.kill()
        second.wait(timeout=5)
        self.assertEqual(self.status(), "unarmed")

    def test_a_wake_releases_the_lease_and_a_re_arm_takes_it_again(self):
        proc = self.spawn()
        self.until("armed")
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                     "--recipient", "bob-dev", "--id", "task-1", "--kind", "request", "--body", "do it")
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(json.loads(out)["kind"], "request")
        self.assertEqual(self.status(), "unarmed", "the gap between a wake and the re-arm reads unarmed")
        self.spawn()
        self.until("armed")

    def test_the_continuous_codex_receiver_is_armed_while_it_listens(self):
        env = {key: value for key, value in self.env.items() if key != "AGENT_HUDDLE_CODEX_SOCKET"}
        proc = subprocess.Popen(self.watch_argv("--codex-thread", THREAD), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=5),
                                 proc.stdout.close(), proc.stderr.close()))
        self.assertEqual(json.loads(proc.stdout.readline())["status"], "listening")
        self.until("armed")
        proc.terminate()
        proc.wait(timeout=5)
        self.assertEqual(self.status(), "unarmed")

    def test_channels_status_does_not_need_a_sql_parameter_per_seat(self):
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db, db:
            db.execute("CREATE TABLE remote_seats(project TEXT, identity TEXT, session TEXT)")
            db.execute("INSERT INTO remote_seats VALUES('demo', 'bob-dev', 'bob-s')")
        lookup = wake.remote_held_seats

        def limited(db, *args):
            # Simulate a roster larger than SQLite's variable limit without thousands of files.
            if hasattr(db, "setlimit"):
                db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
            return lookup(db, *args)

        with mock.patch.object(wake, "remote_held_seats", limited):
            rows = self.run_cli("channels", "--project", "demo")
        self.assertEqual({row["identity"]: row["listener"] for row in rows},
                         {"alice-dev": "unarmed", "bob-dev": "unknown"})

    def test_channels_and_send_report_local_listener_status_and_unknown_on_probe_failure(self):
        rows = self.run_cli("channels", "--project", "demo", "--channel", "dev")
        self.assertEqual({row["identity"]: row["listener"] for row in rows},
                         {"alice-dev": "unarmed", "bob-dev": "unarmed"})
        unarmed = self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                               "--recipient", "bob-dev", "--id", "before-arm", "--kind", "note", "--body", "hi")
        self.assertEqual((unarmed["recipient_seat"], unarmed["recipient_listener"]), ("held", "unarmed"))

        proc = self.spawn()
        self.until("armed")
        rows = self.run_cli("channels", "--project", "demo", "--channel", "dev")
        self.assertEqual({row["identity"]: row["listener"] for row in rows},
                         {"alice-dev": "unarmed", "bob-dev": "armed"})
        armed = self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                             "--recipient", "bob-dev", "--id", "while-armed", "--kind", "note", "--body", "hi")
        self.assertEqual((armed["recipient_seat"], armed["recipient_listener"]), ("held", "armed"))
        self.assertNotIn("bob-s", json.dumps(rows) + json.dumps(armed))

        with mock.patch.object(wake, "listener_status", return_value="unknown"):
            unknown_rows = self.run_cli("channels", "--project", "demo", "--channel", "dev")
            unknown_send = self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                                        "--recipient", "bob-dev", "--id", "probe-unknown", "--kind", "note",
                                        "--body", "hi")
        self.assertEqual({row["identity"]: row["listener"] for row in unknown_rows},
                         {"alice-dev": "unknown", "bob-dev": "unknown"})
        self.assertEqual(unknown_send["recipient_listener"], "unknown")

        with mock.patch.object(wake, "remote_held_seats", side_effect=sqlite3.OperationalError("busy")):
            err_rows = self.run_cli("channels", "--project", "demo", "--channel", "dev")
            err_send = self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                                    "--recipient", "bob-dev", "--id", "remote-check-err", "--kind", "note",
                                    "--body", "hi")
        self.assertEqual({row["identity"]: row["listener"] for row in err_rows},
                         {"alice-dev": "unknown", "bob-dev": "unknown"})
        self.assertEqual((err_send["state"], err_send["recipient_listener"]), ("queued", "unknown"))
        stored = self.run_cli("show", "--project", "demo", "--agent", "bob-dev", "--id", "remote-check-err")
        self.assertEqual(stored["message_id"], "remote-check-err")

        proc.kill()
        proc.wait(timeout=5)
        self.until("unarmed")
        after = self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                             "--recipient", "bob-dev", "--id", "after-kill", "--kind", "note", "--body", "hi")
        self.assertEqual((after["recipient_seat"], after["recipient_listener"]), ("held", "unarmed"))

    def test_team_join_reports_listener_status_for_the_joined_seat(self):
        workspace = self.top / "repo"
        workspace.mkdir(mode=0o700)
        self.run_cli("team-bind", "--workspace", str(workspace), "--project", "demo", "--default-channel", "dev")

        def team_join():
            out, err = io.StringIO(), io.StringIO()
            argv = ["agent-huddle", "team-join", "--workspace", str(workspace), "--agent", "bob",
                    "--session", "bob-s", "--channel", "dev"]
            with mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
                code = cli.entrypoint()
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

        before = team_join()
        self.assertEqual((before["identity"], before["listener"]), ("bob-dev", "unarmed"))
        proc = self.spawn()
        self.until("armed")
        during = team_join()
        self.assertEqual((during["identity"], during["listener"]), ("bob-dev", "armed"))
        proc.kill()
        proc.wait(timeout=5)
        self.until("unarmed")

    def test_local_adapter_send_reports_recipient_listener_status(self):
        from agent_huddle.adapter import Adapter
        workspace = self.top / "adapter-repo"
        workspace.mkdir(mode=0o700)
        self.run_cli("team-bind", "--workspace", str(workspace), "--project", "demo", "--default-channel", "dev")
        self.run_cli("leave", "--project", "demo", "--agent", "alice", "--channel", "dev", "--session", "alice-s")
        adapter = Adapter("alice", workspace=str(workspace), environ=self.env)
        self.addCleanup(adapter.close)
        meta = {"thread_id": "alice-thread-1"}
        adapter.join({"channel": "dev"}, meta)
        before = adapter.send({"recipient_role": "bob", "message_id": "a-before", "body": "hi", "kind": "note"}, meta)
        self.assertEqual((before["recipient_seat"], before["recipient_listener"]), ("held", "unarmed"))
        proc = self.spawn()
        self.until("armed")
        during = adapter.send({"recipient_role": "bob", "message_id": "a-during", "body": "hi", "kind": "note"}, meta)
        self.assertEqual((during["recipient_seat"], during["recipient_listener"]), ("held", "armed"))
        proc.kill()
        proc.wait(timeout=5)
        self.until("unarmed")


if __name__ == "__main__":
    unittest.main()
