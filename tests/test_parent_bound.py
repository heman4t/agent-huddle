"""Tests for `watch --requests-only --once --stop-with-parent`: a host-owned one-shot wait ends with its starter.

After host restarts, one-shot watches were seen running under init for days, holding their seat's listener lease
and competing for the restarted chat's wakes. With --stop-with-parent the watch follows the process that started
it through an OS exit event, checks that process before it reserves a request, and stops with exit 3 when it
exits. Without the flag nothing changes, and the continuous Codex receiver keeps running on its own by design.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

from agent_huddle import cli, parent_exit

import test_listener_status as base

THREAD = base.THREAD


class ParentBoundTests(base.SeatCase):
    def setUp(self):
        super().setUp()
        self.finished = set()  # stdout pipes that reached EOF: their writers have exited, so never kill those pids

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
            if parent.stdout not in self.finished:  # a child seen to exit may have had its pid reused
                self.kill_quietly(child)  # only the process this test started, by its recorded pid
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
        if done.wait(seconds):
            self.finished.add(stream)
            return True
        return False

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
        command = " ".join(f"'{part}'" for part in self.watch_argv("--once", "--stop-with-parent", "--seconds", "10"))
        shell = subprocess.Popen(["/bin/sh", "-c", command + " & echo $!; wait; true"], env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (shell.poll() is None and shell.kill(), shell.wait(timeout=5), shell.stdout.close()))
        watch = int(shell.stdout.readline())
        # Runs before the pipe closes (cleanups unwind in reverse): a watch that failed to stop is killed first.
        self.addCleanup(lambda: shell.stdout in self.finished or self.kill_quietly(watch))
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

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, signal.SIGKILL if os.name != "nt" else signal.SIGTERM)
        except OSError:
            pass

    def follow(self, starter, **patches):
        """Enter stop_when_parent_exits as if this process had been started by `starter`; return (stops, alive, err)."""
        stops, err = [], io.StringIO()
        with mock.patch.object(parent_exit, "STARTER", starter), redirect_stderr(err), \
                mock.patch.multiple(parent_exit, **patches) if patches else nullcontext():
            with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
                return stops, alive(), err.getvalue()

    def test_a_starter_that_is_gone_before_the_wait_begins_stops_the_watch_at_once(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=5)  # exited and reaped: no process has this pid now
        stops, alive, err = self.follow(gone.pid)
        self.assertEqual((stops, alive), ([1], False))
        self.assertIn("has exited", err)

    @unittest.skipIf(os.name == "nt", "Windows keeps the creation-time parent id; there is no reparenting")
    def test_a_starter_that_exits_while_the_wait_is_being_set_up_stops_the_watch(self):
        # The starter was alive when this process loaded and is gone (this process reparented) by the recheck.
        with mock.patch.object(parent_exit.os, "getppid", return_value=1):
            stops, alive, err = self.follow(os.getpid())
        self.assertEqual((stops, alive), ([1], False))
        self.assertIn("has exited", err)

    def test_a_watch_loaded_without_a_starting_process_says_so_and_runs_unbound(self):
        # A container's first process or a detached start: a live host may be pid 1, so this is not proof it is gone.
        stops, alive, err = self.follow(1)
        self.assertEqual((stops, alive), ([], True))
        self.assertIn("no starting process to follow", err)
        self.assertIn("exited before the watch loaded", err)  # the orphan case, adopted by init
        self.assertIn("unbound", err)

    @unittest.skipIf(os.name == "nt", "the fallback reads the reparenting that POSIX does at a parent's exit")
    def test_an_unbound_watch_still_sees_a_starter_that_has_since_exited(self):
        refused = mock.Mock(side_effect=OSError("no exit event here"))
        stops, err = [], io.StringIO()
        with mock.patch.object(parent_exit, "STARTER", os.getppid()), mock.patch.object(parent_exit, "_ParentExit",
                                                                                     refused), redirect_stderr(err):
            with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
                self.assertTrue(alive())
                with mock.patch.object(parent_exit.os, "getppid", return_value=1):  # the starter exits
                    self.assertFalse(alive())
        self.assertEqual(stops, [])
        self.assertIn("checking it only before taking a request", err.getvalue())

    def test_a_starter_exit_during_teardown_leaves_the_closed_mail_watch_alone(self):
        @contextmanager
        def exits_during_teardown(stop):
            try:
                yield lambda: True
            finally:
                stop()  # the exit event lands after the mail watch has closed

        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.2"]
        err = io.StringIO()
        with mock.patch.object(parent_exit, "stop_when_parent_exits", exits_during_teardown), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 3, err.getvalue())

    def test_a_starter_that_exits_before_the_lease_is_taken_never_arms_the_seat(self):
        from agent_huddle.wake import WakeCursor

        @contextmanager
        def gone_after_entry(stop):
            answers = iter([True])  # alive at entry, gone by the time the lease would be taken
            yield lambda: next(answers, False)

        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.2"]
        with mock.patch.object(parent_exit, "stop_when_parent_exits", gone_after_entry), \
                mock.patch.object(WakeCursor, "armed", autospec=True, side_effect=WakeCursor.armed) as arming, \
                mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.entrypoint(), 3)
        self.assertEqual(arming.call_count, 0)

    def follow_on_windows(self, executable, base):
        """follow() with os.name "nt" inside parent_exit only, run by `executable` over the base interpreter `base`."""
        waiter = mock.Mock(**{"exited.return_value": False, "wait.return_value": False})
        factory = mock.Mock(return_value=waiter)
        with mock.patch.object(parent_exit, "os", types.SimpleNamespace(name="nt", getppid=os.getppid)), \
                mock.patch.object(parent_exit.sys, "executable", executable), \
                mock.patch.object(parent_exit.sys, "_base_executable", base, create=True):
            return (*self.follow(4242, _ParentExit=factory), factory)

    def test_on_windows_a_watch_run_through_a_venv_launcher_says_it_is_unbound(self):
        # A venv's Scripts\python.exe is a launcher that starts the base interpreter and waits for it: the parent
        # is the launcher, alive as long as the watch. The grandparent is not inferred without a way to check it.
        stops, alive, err, factory = self.follow_on_windows(r"C:\work\env\Scripts\python.exe",
                                                            r"C:\Python312\python.exe")
        self.assertEqual((stops, alive), ([], True))
        factory.assert_not_called()
        self.assertIn("venv launcher", err)
        self.assertIn("waiting unbound", err)

    def test_on_windows_a_native_interpreter_follows_its_starter(self):
        stops, alive, err, factory = self.follow_on_windows(r"C:\Python312\python.exe", r"C:\Python312\python.exe")
        self.assertEqual((stops, alive, err), ([], True, ""))
        factory.assert_called_once_with(4242)

    def test_a_starter_that_cannot_be_followed_is_reported_and_the_watch_runs_unbound(self):
        refused = mock.Mock(side_effect=PermissionError("not allowed"))
        stops, alive, err = self.follow(os.getppid(), _ParentExit=refused)
        self.assertEqual((stops, alive), ([], True))
        self.assertIn("cannot follow", err)
        self.assertIn("PermissionError", err)
        self.assertIn("unbound", err)

    def test_the_starter_is_followed_before_the_listener_lease_is_taken(self):
        from agent_huddle import wake
        seen = []

        @contextmanager
        def records_the_lease(stop):
            seen.append(wake.listener_status(self.root, "demo", "bob-dev", environ=self.env))
            yield lambda: True

        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.2"]
        with mock.patch.object(parent_exit, "stop_when_parent_exits", records_the_lease), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.entrypoint(), 3)
        self.assertEqual(seen, ["unarmed"])

    @unittest.skipIf(os.name == "nt", "the child waits to be reparented, which Windows never does")
    def test_a_starter_that_exits_after_launch_but_before_the_watch_begins_still_stops_it(self):
        # The process loads, the starter exits, and only then does the watch start: it must not wait unbound.
        child = ("import os, sys, time\n"
                 "from agent_huddle import parent_exit\n"
                 "print('loaded', os.getpid(), flush=True)\n"
                 "while os.getppid() == parent_exit.STARTER:\n"
                 "    time.sleep(0.01)\n"
                 "from agent_huddle.cli import entrypoint\n"
                 "sys.argv = ['agent-huddle', *sys.argv[1:]]\n"
                 "raise SystemExit(entrypoint())\n")
        self.send("for-the-next-chat")
        watch = self.watch_argv("--once", "--stop-with-parent", "--seconds", "5")
        argv = [sys.executable, "-B", "-c", child, *watch[watch.index("--root"):]]
        script = ("import subprocess, sys, time\n"
                  f"subprocess.Popen({argv!r}, stdout=sys.stdout, stderr=subprocess.STDOUT)\n"
                  "time.sleep(600)\n")
        parent = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: (parent.poll() is None and parent.kill(), parent.wait(timeout=5),
                                 parent.stdout.close()))
        word, pid = parent.stdout.readline().split()
        self.assertEqual(word, "loaded")
        self.addCleanup(lambda: parent.stdout in self.finished or self.kill_quietly(int(pid)))  # only our child
        parent.kill()
        parent.wait(timeout=5)
        seen, rest = set(), []
        reader = threading.Thread(target=lambda: rest.append(parent.stdout.read()), daemon=True)
        reader.start()
        deadline = time.monotonic() + 5
        while reader.is_alive() and time.monotonic() < deadline:
            seen.add(self.status())
            time.sleep(0.01)
        self.assertFalse(reader.is_alive(), "the watch kept waiting after its starter exited")
        self.finished.add(parent.stdout)
        self.assertNotIn('"kind"', rest[0], "the watch announced a request for a chat that had gone")
        self.assertIn("has exited", rest[0])  # it followed the starter it loaded with, not whatever adopted it
        self.assertNotIn("armed", seen)
        heir = self.spawn("--once", "--seconds", "3")
        stdout, stderr = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)["kind"], "request")

    def test_a_live_starter_reads_alive_and_nothing_stops(self):
        stops = []
        with parent_exit.stop_when_parent_exits(lambda: stops.append(1)) as alive:
            self.assertTrue(alive())
        self.assertEqual(stops, [])
        self.assertFalse([t for t in threading.enumerate() if t.name == "huddle-parent-exit"],
                         "the follower thread outlived the wait")

    def test_a_starter_found_dead_before_reservation_leaves_the_request_for_the_next_listener(self):
        # Alive at entry, at the lease and at the loop's check; gone by the selection, before its exit event arrives.
        @contextmanager
        def gone_but_unannounced(stop):
            answers = iter([True, True, True])
            yield lambda: next(answers, False)

        self.assert_unreserved_then_delivered(gone_but_unannounced)

    def test_a_starter_that_exits_while_the_request_is_read_leaves_it_unreserved(self):
        # The read finds the request, and the starter exits before the watch reserves it.
        from agent_huddle import wake
        gone, real = threading.Event(), wake.next_request

        def read_then_lose_the_starter(*args, **kwargs):
            found = real(*args, **kwargs)
            gone.set()
            return found

        @contextmanager
        def follows(stop):
            yield lambda: not gone.is_set()

        with mock.patch.object(wake, "next_request", side_effect=read_then_lose_the_starter):
            self.assert_unreserved_then_delivered(follows)

    def test_a_starter_that_exits_during_admission_releases_the_request_to_the_next_listener_once(self):
        # The selection read finds and reserves the request; the starter exits during the re-read that admits it.
        from agent_huddle import wake
        gone, real, reads = threading.Event(), wake.next_request, []

        def lose_the_starter_on_the_admission_read(*args, **kwargs):
            found = real(*args, **kwargs)
            reads.append(found)
            if len(reads) == 2:
                gone.set()
            return found

        @contextmanager
        def follows(stop):
            yield lambda: not gone.is_set()

        self.send("must-survive")
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.3"]
        with mock.patch.object(parent_exit, "stop_when_parent_exits", follows), \
                mock.patch.object(wake, "next_request", side_effect=lose_the_starter_on_the_admission_read), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 3, err.getvalue())
        self.assertEqual(reads[:2], ["must-survive", "must-survive"])
        self.assertEqual(out.getvalue(), "", "the watch announced a request for a starter that had exited")
        heir = self.spawn("--once", "--seconds", "3")
        stdout, stderr = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, stderr)
        self.assertEqual([json.loads(line)["kind"] for line in stdout.splitlines()], ["request"])
        again = self.spawn("--once", "--seconds", "0.3")
        self.assertEqual(again.communicate(timeout=5)[0], "")
        self.assertEqual(again.returncode, 3)

    def test_a_watch_that_sees_its_starter_gone_ends_without_waiting_for_mail(self):
        # No exit event (unbound): the loss is seen only by the check after the read, and nothing will call stop().
        from agent_huddle import wake
        gone, real = threading.Event(), wake.next_request

        def read_then_lose_the_starter(*args, **kwargs):
            found = real(*args, **kwargs)
            gone.set()
            return found

        @contextmanager
        def unbound(stop):
            yield lambda: not gone.is_set()

        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "5"]
        started = time.monotonic()
        with mock.patch.object(parent_exit, "stop_when_parent_exits", unbound), \
                mock.patch.object(wake, "next_request", side_effect=read_then_lose_the_starter), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.entrypoint(), 3)
        self.assertLess(time.monotonic() - started, 1.0, "the watch kept waiting after it saw its starter gone")

    @unittest.skipIf(os.name == "nt", "SIGTERM is TerminateProcess on Windows: no handler runs")
    def test_a_second_termination_inside_the_first_handler_still_ends_the_watch(self):
        # The second signal is sent from inside MailChanges.stop and inside threading.Event.set on the main thread,
        # where an Event holds its own plain Lock: a handler that took any lock its thread may hold would hang.
        script = ("import os, signal, sys, threading\n"
                  "from agent_huddle import cli, mail_events\n"
                  "real_stop, real_set, fired, fired_in_set = mail_events.MailChanges.stop, threading.Event.set, [], []\n"
                  "def stop_with_a_second_term(self):\n"
                  "    if not fired:\n"
                  "        fired.append(1)\n"
                  "        os.kill(os.getpid(), signal.SIGTERM)  # lands while the first handler runs\n"
                  "    return real_stop(self)\n"
                  "def set_with_a_second_term(self):\n"
                  "    with self._cond:\n"
                  "        self._flag = True\n"
                  "        if not fired_in_set and threading.current_thread() is threading.main_thread():\n"
                  "            fired_in_set.append(1)\n"
                  "            os.kill(os.getpid(), signal.SIGTERM)  # lands while this thread holds the event's lock\n"
                  "        self._cond.notify_all()\n"
                  "mail_events.MailChanges.stop = stop_with_a_second_term\n"
                  "threading.Event.set = set_with_a_second_term\n"
                  "real_signal = signal.signal\n"
                  "def announce(number, handler):\n"
                  "    previous = real_signal(number, handler)\n"
                  "    if number == signal.SIGTERM and callable(handler):\n"
                  "        print('handler', flush=True)\n"
                  "    return previous\n"
                  "signal.signal = announce\n"
                  f"sys.argv = {self.watch_argv('--once', '--seconds', '10')[3:]!r}\n"
                  "sys.exit(cli.entrypoint())\n")
        proc = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():  # only the process this test started, through its own handle
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                stream.close()

        self.addCleanup(cleanup)
        self.assertEqual(proc.stdout.readline().strip(), "handler")
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.fail("the watch hung when a second SIGTERM arrived inside its handler")
        self.assertEqual(proc.returncode, 3, proc.stderr.read())

    @unittest.skipIf(os.name == "nt", "SIGTERM is TerminateProcess on Windows: no handler runs")
    def test_a_termination_during_the_codex_receivers_retry_backoff_ends_it(self):
        # The receiver's provider call fails, so it backs off. One SIGTERM lands at the edge of that wait, where a
        # threading.Event would hold its own Lock on this thread; the handler must not need it.
        script = ("import os, signal, sys, threading\n"
                  "from agent_huddle import cli, codex_wake\n"
                  "refused, fired = [], []\n"
                  "def refuse(socket_path, thread):\n"
                  "    refused.append(1)\n"
                  "    print('refused', flush=True)\n"
                  "    return False\n"
                  "codex_wake.notify = refuse\n"
                  "real_wait = threading.Event.wait\n"
                  "def wait_with_a_term(self, timeout=None):\n"
                  "    with self._cond:\n"
                  "        if refused and not fired and timeout is not None and "
                  "threading.current_thread() is threading.main_thread():\n"
                  "            fired.append(1)\n"
                  "            os.kill(os.getpid(), signal.SIGTERM)\n"
                  "        if self._flag:\n"
                  "            return True\n"
                  "        return self._cond.wait(timeout)\n"
                  "threading.Event.wait = wait_with_a_term\n"
                  f"sys.argv = {self.watch_argv('--codex-thread', THREAD)[3:]!r}\n"
                  "sys.exit(cli.entrypoint())\n")
        proc = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():  # only the process this test started, through its own handle
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                stream.close()

        self.addCleanup(cleanup)
        self.assertEqual(json.loads(proc.stdout.readline())["status"], "listening")
        self.send("needs-a-retry")
        self.assertEqual(proc.stdout.readline().strip(), "refused")
        self.assertEqual(proc.stdout.readline().strip(), "refused")  # after the 1 s backoff; now it waits 2 s
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)  # the host's own stop, inside the 2 s backoff
        try:
            proc.wait(timeout=1)  # at once, not when the backoff runs out
        except subprocess.TimeoutExpired:
            self.fail("the Codex receiver hung, or sat out its backoff, after a SIGTERM")
        self.assertEqual(proc.returncode, 3, proc.stderr.read())

    def test_mail_during_the_codex_receivers_backoff_cannot_postpone_its_retry(self):
        # Other seats keep writing while the receiver backs off: each wait sees a change at once, yet the 1 s
        # retry must still come when it is due.
        script = ("import os, sqlite3, sys, time\n"
                  "from agent_huddle import cli, codex_wake, mail_events\n"
                  "refused, writes = [], [0]\n"
                  "def refuse(socket_path, thread):\n"
                  "    refused.append(1)\n"
                  "    print('refused', flush=True)\n"
                  "    return False\n"
                  "codex_wake.notify = refuse\n"
                  "real_wait = mail_events.MailChanges.wait\n"
                  "def after_a_write(self, timeout=None):\n"
                  "    if refused:\n"
                  "        writes[0] += 1\n"
                  f"        db = sqlite3.connect({str(self.root / 'mailbox.sqlite3')!r}, timeout=5)\n"
                  "        now = time.time()\n"
                  "        with db:\n"
                  "            db.execute(\"INSERT INTO messages (project, message_id, sender, recipient, reply_to, body, \"\n"
                  "                       \"created_at, expires_at, state, updated_at, kind) VALUES \"\n"
                  "                       \"('demo', ?, 'alice-dev', 'alice-dev', NULL, 'noise', ?, ?, 'queued', ?, 'note')\",\n"
                  "                       (f'noise-{writes[0]}', now, now + 3600, now))\n"
                  "        db.close()\n"
                  "    return real_wait(self, timeout)\n"
                  "mail_events.MailChanges.wait = after_a_write\n"
                  f"sys.argv = {self.watch_argv('--codex-thread', THREAD, '--seconds', '1.6')[3:]!r}\n"
                  "sys.exit(cli.entrypoint())\n")
        proc = subprocess.Popen([sys.executable, "-B", "-c", script], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():  # only the process this test started, through its own handle
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                stream.close()

        self.addCleanup(cleanup)
        self.assertEqual(json.loads(proc.stdout.readline())["status"], "listening")
        self.send("needs-a-retry")
        rest, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 3, err)
        self.assertGreaterEqual(rest.splitlines().count("refused"), 2, "mail postponed the receiver's retry")

    def test_a_notice_that_cannot_be_written_leaves_the_request_for_the_next_listener(self):
        class ClosedPipe(io.StringIO):  # stdout whose reader has gone: Python ignores SIGPIPE, so writes raise
            encoding = "utf-8"

            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

        self.send("must-survive")
        err = io.StringIO()
        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "2"]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(ClosedPipe()), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 2)
        self.assertIn("Broken pipe", err.getvalue())
        heir = self.spawn("--once", "--seconds", "3")
        stdout, stderr = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)["kind"], "request")

    def test_a_closed_stdout_pipe_leaves_the_request_for_the_next_listener(self):
        # With default buffering the first OS write can happen at flush, or even at interpreter shutdown.
        self.send("reader-gone")
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            failed = subprocess.run(self.watch_argv("--once", "--seconds", "2"), env=self.env,
                                    stdout=pipe, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(failed.returncode, 2, failed.stderr)
        heir = self.spawn("--once", "--seconds", "2")
        out, err = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, err)
        self.assertEqual(json.loads(out)["kind"], "request")

    def test_a_timeout_before_output_leaves_the_request_for_the_next_listener(self):
        from agent_huddle import wake
        self.send("before-output")
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-huddle", *self.watch_argv("--once", "--seconds", "2")[4:]]
        with mock.patch.object(wake, "next_request", side_effect=["before-output", TimeoutError("read timed out")]), \
                mock.patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 2, err.getvalue())
        self.assertEqual(out.getvalue(), "")
        heir = self.spawn("--once", "--seconds", "2")
        stdout, stderr = heir.communicate(timeout=5)
        self.assertEqual(heir.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)["kind"], "request")

    def test_a_stream_that_forwards_a_line_then_raises_in_write_does_not_wake_twice(self):
        reader = []

        class ForwardingStream(io.StringIO):
            def write(self, text):
                reader.append(text)
                raise TimeoutError("acknowledgement lost")

        self.send("write-uncertain")
        self.assert_written_once_and_kept(ForwardingStream(), reader)

    def test_a_notice_that_may_have_been_written_keeps_its_reservation(self):
        # The whole line reaches the reader, then flush fails: a second notice would wake the chat twice.
        for error in (OSError(5, "Input/output error"), TimeoutError("flush timed out")):
            with self.subTest(error=type(error).__name__):
                reader = []

                class WrittenThenFails(io.StringIO):
                    encoding = "utf-8"

                    def write(self, text):
                        reader.append(text)
                        return len(text)

                    def flush(self):
                        if reader:
                            raise error

                message_id = f"once-{type(error).__name__}"
                self.send(message_id)
                self.assert_written_once_and_kept(WrittenThenFails(), reader)

    def test_a_notice_whose_read_transaction_fails_to_end_keeps_its_reservation(self):
        out, real, failed = io.StringIO(), cli.Mailbox.transaction, []

        @contextmanager
        def ends_badly_after_the_notice(mailbox):
            with real(mailbox):
                yield
            if '"kind": "request"' in out.getvalue() and not failed:
                failed.append(1)
                raise sqlite3.OperationalError("disk I/O error")

        self.send("once-unwound")
        with mock.patch.object(cli.Mailbox, "transaction", ends_badly_after_the_notice):
            self.assert_written_once_and_kept(out, None)
        self.assertEqual(failed, [1])

    def assert_written_once_and_kept(self, stdout, reader):
        """The watch reports the delivery as uncertain and keeps the cursor; a fresh watch stays quiet."""
        err = io.StringIO()
        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "2"]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(err):
            self.assertEqual(cli.entrypoint(), 0, err.getvalue())
        written = "".join(reader) if reader is not None else stdout.getvalue()
        self.assertEqual([json.loads(line)["kind"] for line in written.splitlines()], ["request"])
        self.assertIn("delivery uncertain", err.getvalue())
        quiet = self.spawn("--once", "--seconds", "0.5")
        self.assertEqual(quiet.communicate(timeout=5)[0], "", "a second listener announced the same request")
        self.assertEqual(quiet.returncode, 3)

    def assert_unreserved_then_delivered(self, follower):
        """A bound watch whose starter is gone by the time it would reserve reserves nothing; the next listener
        receives the request."""
        from agent_huddle.wake import WakeCursor
        self.send("must-survive")
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-huddle", "--root", str(self.root), "watch", "--requests-only", "--once", "--stop-with-parent",
                "--project", "demo", "--agent", "bob-dev", "--session", "bob-s", "--seconds", "0.3"]
        with mock.patch.object(parent_exit, "stop_when_parent_exits", follower), \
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
