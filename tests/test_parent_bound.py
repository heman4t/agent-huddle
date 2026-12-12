"""Tests for `watch --requests-only --once --stop-with-parent`: a host-owned one-shot wait ends with its starter.

After host restarts, one-shot watches were seen running under init for days, holding their seat's listener lease
and competing for the restarted chat's wakes. With --stop-with-parent the watch follows the process that started
it through an OS exit event, checks that process before it reserves a request, and stops with exit 3 when it
exits. Without the flag nothing changes, and the continuous Codex receiver keeps running on its own by design.
"""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from agent_huddle import cli, parent_exit

import test_listener_status as base

THREAD = base.THREAD


class ParentBoundTests(base.SeatCase):
    def starter(self, argv, *, extra=""):
        """A parent process that starts argv, prints its pid, and waits; the watch inherits the parent's stdout."""
        script = ("import subprocess, sys, time\n"
                  f"child = subprocess.Popen({argv!r}, stdout=sys.stdout{extra})\n"
                  "print(child.pid, flush=True)\n"
                  "time.sleep(600)\n")
        parent = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True)
        child = int(parent.stdout.readline())

        def cleanup():
            for pid in (child,):  # only the processes this test started, by their recorded pid
                try:
                    os.kill(pid, signal.SIGKILL if os.name != "nt" else signal.SIGTERM)
                except OSError:
                    pass
            if parent.poll() is None:
                parent.kill()
            parent.wait(timeout=5)
            parent.stdout.close()

        self.addCleanup(cleanup)
        return parent, child

    def ended(self, stream, seconds=5.0):
        """True once every holder of stream's write end has exited (EOF)."""
        done = threading.Event()
        threading.Thread(target=lambda: (stream.read(), done.set()), daemon=True).start()
        return done.wait(seconds)

    def send(self, message_id):
        self.run_cli("send", "--project", "demo", "--sender", "alice-dev", "--session", "alice-s",
                     "--recipient", "bob-dev", "--id", message_id, "--kind", "request", "--body", "work")

    def test_the_flag_belongs_to_a_one_shot_request_watch(self):
        for args in (["--once", "--stop-with-parent"],
                     ["--requests-only", "--session", "bob-s", "--stop-with-parent"],
                     ["--requests-only", "--session", "bob-s", "--codex-thread", THREAD, "--stop-with-parent"]):
            out, err = io.StringIO(), io.StringIO()
            argv = ["agent-huddle", "--root", str(self.root), "watch", "--project", "demo", "--agent", "bob-dev",
                    *args]
            with mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.entrypoint(), 2, args)
            self.assertIn("--stop-with-parent", json.loads(err.getvalue())["error"])

    def test_a_bound_watch_exits_when_its_starter_dies_and_a_fresh_one_gets_the_next_request_once(self):
        parent, _ = self.starter(self.watch_argv("--once", "--stop-with-parent"))
        self.until("armed")
        parent.kill()
        parent.wait(timeout=5)
        self.assertTrue(self.ended(parent.stdout), "the bound watch kept running after its starter died")
        self.until("unarmed", seconds=1)
        self.send("after-the-restart")
        fresh = self.spawn("--once", "--stop-with-parent")
        out, err = fresh.communicate(timeout=5)
        self.assertEqual(fresh.returncode, 0, err)
        self.assertEqual(json.loads(out)["kind"], "request")
        again = self.spawn("--once", "--stop-with-parent", "--seconds", "0.3")
        out, err = again.communicate(timeout=5)
        self.assertEqual((again.returncode, out), (3, ""), err)

    @unittest.skipIf(os.name == "nt", "a POSIX launcher shell")
    def test_a_launcher_shell_that_is_killed_takes_its_bound_watch_with_it(self):
        command = " ".join(f"'{part}'" for part in self.watch_argv("--once", "--stop-with-parent"))
        shell = subprocess.Popen(["/bin/sh", "-c", command + "; true"], env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (shell.poll() is None and shell.kill(), shell.wait(timeout=5), shell.stdout.close()))
        self.until("armed")
        shell.kill()  # SIGKILL to the shell alone, as a host that ends the chat but not its children would
        shell.wait(timeout=5)
        self.assertTrue(self.ended(shell.stdout), "the bound watch outlived its launcher shell")
        self.until("unarmed", seconds=1)

    def test_without_the_flag_a_watch_outlives_its_starter(self):
        parent, child = self.starter(self.watch_argv("--once"), extra=", stderr=subprocess.DEVNULL")
        self.until("armed")
        parent.kill()
        parent.wait(timeout=5)
        time.sleep(0.5)
        self.assertEqual(self.status(), "armed")

    def test_the_continuous_codex_receiver_outlives_the_process_that_started_it(self):
        parent, child = self.starter(self.watch_argv("--codex-thread", THREAD),
                                     extra=", stderr=subprocess.DEVNULL")
        self.until("armed")
        parent.kill()
        parent.wait(timeout=5)
        time.sleep(0.5)
        self.assertEqual(self.status(), "armed")

    def test_a_starter_that_is_gone_before_the_wait_begins_stops_the_watch_at_once(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=5)  # exited and reaped: no process has this pid now
        stops = []
        with mock.patch.object(parent_exit.os, "getppid", return_value=gone.pid):
            with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
                self.assertEqual(stops, [1])
                self.assertFalse(alive())

    @unittest.skipIf(os.name == "nt", "Windows keeps the creation-time parent id; there is no reparenting")
    def test_a_starter_that_exits_while_the_wait_is_being_set_up_stops_the_watch(self):
        # The parent is alive when its pid is read and gone (reparented to init) by the recheck.
        stops = []
        with mock.patch.object(parent_exit.os, "getppid", side_effect=[os.getpid(), 1]):
            with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
                self.assertEqual(stops, [1])
                self.assertFalse(alive())

    def test_a_live_starter_reads_alive_and_nothing_stops(self):
        stops = []
        with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
            self.assertTrue(alive())
        self.assertEqual(stops, [])
        self.assertFalse([t for t in threading.enumerate() if t.name == "huddle-parent-exit"],
                         "the follower thread outlived the wait")

    def test_a_starter_found_dead_before_reservation_leaves_the_request_for_the_next_listener(self):
        # The starter exits after the loop's check and before selection; its exit event has not arrived yet.
        @contextmanager
        def gone_but_unannounced(stop):
            answers = iter([True])
            yield lambda: next(answers, False)

        self.send("must-survive")
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.3"]
        from agent_huddle.wake import WakeCursor
        with mock.patch.object(parent_exit, "stop_when_parent_exits", gone_but_unannounced), \
                mock.patch.object(WakeCursor, "_save", autospec=True, side_effect=WakeCursor._save) as reserve, \
                mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 3, err.getvalue())
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(reserve.call_count, 0, "the request was reserved for a starter already gone")
        heir = self.spawn("--once", "--seconds", "3")
        stdout, stderr = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)["kind"], "request")


if __name__ == "__main__":
    unittest.main()
