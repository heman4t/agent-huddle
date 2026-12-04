"""Codex wake uses the host's queue for one specific thread."""
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from uuid import uuid4
from unittest import mock

from agent_huddle import codex_wake


@unittest.skipUnless(os.name == "posix", "Codex wake needs a private Unix app-server socket")
class CodexWakeTests(unittest.TestCase):
    thread = "12345678-1234-4567-89ab-123456789abc"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.socket = self.top / "ctl"
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.socket))
        self.socket.chmod(0o600)
        self.listener = listener
        which = mock.patch.object(codex_wake.shutil, "which", return_value="/opt/bin/codex")
        self.addCleanup(which.stop)
        which.start()
        run = mock.patch.object(codex_wake.subprocess, "run", return_value=subprocess.CompletedProcess([], 0))
        self.addCleanup(run.stop)
        self.run_queue = run.start()

    def test_targets_only_the_selected_socket_and_canonical_uuid(self):
        self.assertTrue(codex_wake.notify(self.socket, self.thread))
        command = self.run_queue.call_args.args[0]
        self.assertEqual(command, ["/opt/bin/codex", "queue", "--remote", f"unix://{self.socket}",
                                   "--thread", self.thread, "--message", codex_wake.NOTICE])
        self.assertNotIn("--resume", command)
        self.assertIs(self.run_queue.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_missing_nonprivate_or_untrusted_endpoints_and_names_never_queue(self):
        for invalid in ["my thread", "--last", "", self.thread.upper(), None]:
            with self.subTest(invalid=invalid):
                self.assertFalse(codex_wake.notify(self.socket, invalid))
        self.assertFalse(codex_wake.notify(self.top / "missing", self.thread))
        self.assertFalse(codex_wake.notify(Path("ctl"), self.thread))
        self.socket.chmod(0o666)
        self.assertFalse(codex_wake.notify(self.socket, self.thread))
        self.socket.chmod(0o600)
        self.top.chmod(0o777)
        self.assertFalse(codex_wake.notify(self.socket, self.thread))
        self.run_queue.assert_not_called()

    def test_native_default_follows_the_owned_private_socket_bookmark(self):
        folder = self.top / "app-server-control"
        folder.mkdir(mode=0o700)
        (folder / "app-server-control.sock").symlink_to(self.socket)
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertTrue(codex_wake.notify(None, self.thread))
        self.assertIn(f"unix://{self.socket}", self.run_queue.call_args.args[0])

    def test_socket_bookmark_cannot_route_through_a_writable_directory(self):
        public = self.top / "writable"
        public.mkdir()
        public.chmod(0o777)
        (public / "redirect").symlink_to(self.socket)
        bookmark = self.top / "bookmark"
        bookmark.symlink_to(public / "redirect")
        self.assertFalse(codex_wake.notify(bookmark, self.thread))
        self.assertFalse(codex_wake.available(bookmark))
        self.run_queue.assert_not_called()

    def set_queue_cli(self, help_text="Usage: codex queue --thread <THREAD> --message <TEXT>"):
        def cli(command, **options):
            return subprocess.CompletedProcess(command, 0, stdout=help_text.encode() if "--help" in command else None)
        self.run_queue.side_effect = cli

    def test_missing_default_uses_native_local_queue_for_exact_joined_thread(self):
        self.set_queue_cli()
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertTrue(codex_wake.notify(None, self.thread))
            self.assertEqual(codex_wake.route(None), "local_queue")
        sent = [call.args[0] for call in self.run_queue.call_args_list if "--help" not in call.args[0]]
        self.assertEqual(sent, [["/opt/bin/codex", "queue", "--thread", self.thread, "--message", codex_wake.NOTICE]])

    def test_owned_dangling_default_is_usable_only_as_a_local_queue_within_the_host_profile(self):
        self.set_queue_cli()
        control = self.top / "app-server-control"
        control.mkdir()
        bookmark = control / "app-server-control.sock"
        bookmark.symlink_to(self.top / "absent-daemon" / "ctl")
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertEqual(codex_wake.route(None, profile="studio-1"), "local_queue")
            self.assertTrue(codex_wake.notify(None, self.thread, profile="studio-1"))
            self.assertEqual(self.run_queue.call_args.args[0], ["/opt/bin/codex", "queue", "--profile", "studio-1",
                             "--thread", self.thread, "--message", codex_wake.NOTICE])
            self.assertFalse(codex_wake.notify(bookmark, self.thread))
            for invalid in ("--remote", "../other", "", "a/b", 5):
                with self.subTest(invalid=invalid):
                    self.assertIsNone(codex_wake.route(None, profile=invalid))
                    self.assertFalse(codex_wake.notify(None, self.thread, profile=invalid))

    def test_local_queue_requires_a_trusted_existing_profile_and_real_cli_queue_support(self):
        self.set_queue_cli("Usage: codex [OPTIONS] [PROMPT]")
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertIsNone(codex_wake.route(None))
            self.assertFalse(codex_wake.notify(None, self.thread))
        self.set_queue_cli()
        for home in (str(self.top / "missing"), "relative-profile"):
            with self.subTest(home=home), mock.patch.dict(os.environ, CODEX_HOME=home):
                self.assertIsNone(codex_wake.route(None))
        self.top.chmod(0o777)
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertIsNone(codex_wake.route(None))
        self.assertTrue(all("--help" in call.args[0] for call in self.run_queue.call_args_list))

    def test_unsafe_default_socket_or_dangling_bookmark_never_falls_back(self):
        self.set_queue_cli()
        folder = self.top / "app-server-control"
        folder.mkdir()
        bookmark = folder / "app-server-control.sock"
        bookmark.touch()
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertFalse(codex_wake.notify(None, self.thread))
            bookmark.unlink()
            public = self.top / "shared"
            public.mkdir()
            public.chmod(0o777)
            bookmark.symlink_to(public / "missing")
            self.assertFalse(codex_wake.notify(None, self.thread))
        self.run_queue.assert_not_called()

    def test_missing_default_bookmark_target_in_an_open_temp_directory_is_untrusted(self):
        public = Path("/tmp").resolve()
        if not public.stat().st_mode & 0o002:
            self.skipTest("this machine has no public temporary directory")
        self.set_queue_cli()
        folder = self.top / "app-server-control"
        folder.mkdir()
        (folder / "app-server-control.sock").symlink_to(public / ("huddle-missing-" + uuid4().hex) / "ctl")
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.assertFalse(codex_wake.notify(None, self.thread))
        self.run_queue.assert_not_called()

    def test_timing_out_before_local_queue_help_can_retry_but_dispatch_is_uncertain(self):
        timeout = subprocess.TimeoutExpired("codex", 2)
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.top)):
            self.run_queue.side_effect = timeout
            self.assertFalse(codex_wake.notify(None, self.thread))
            self.run_queue.side_effect = [subprocess.CompletedProcess([], 0, stdout=b"--thread --message"), timeout]
            with self.assertRaises(TimeoutError):
                codex_wake.notify(None, self.thread)

    def test_readiness_needs_a_listening_private_socket_and_sends_no_command(self):
        self.assertFalse(codex_wake.available(self.socket))
        self.listener.listen(1)
        self.assertEqual(codex_wake.route(self.socket), "private_socket")
        with self.listener.accept()[0] as accepted:
            self.assertEqual(accepted.recv(1024), b"")
        self.socket.chmod(0o666)
        self.assertFalse(codex_wake.available(self.socket))
        self.run_queue.assert_not_called()

    def test_uncertain_delivery_cannot_be_mistaken_for_a_retryable_failure(self):
        self.run_queue.side_effect = subprocess.TimeoutExpired("codex", 5)
        with self.assertRaises(TimeoutError):
            codex_wake.notify(self.socket, self.thread)
        self.run_queue.side_effect = None
        self.run_queue.return_value = subprocess.CompletedProcess([], 1)
        with self.assertRaises(TimeoutError):
            codex_wake.notify(self.socket, self.thread)
