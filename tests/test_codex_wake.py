"""Codex wake uses the host's queue for one specific thread."""
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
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

    def test_readiness_needs_a_listening_private_socket_and_sends_no_command(self):
        self.assertFalse(codex_wake.available(self.socket))
        self.listener.listen(1)
        self.assertTrue(codex_wake.available(self.socket))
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
