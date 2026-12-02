"""Seat leases: an OS lock that try_acquire takes or refuses at once and that the holder's death frees.

Lease.try_acquire(path) returns a Lease or None immediately; Lease.close() releases it. Every lock file lives in a
fresh temporary directory. The integration test speaks stdio to the adapter once its public CLI subcommand is wired.
"""
import asyncio
from contextlib import closing
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

import agent_huddle
from agent_huddle.cli import Mailbox, create_configuration, load_configuration
from agent_huddle.discovery import bind


def _hold(path, pipe):
    from agent_huddle.leases import Lease
    try:
        lease = Lease.try_acquire(path)
        pipe.send(lease is not None)
        if lease is not None:
            pipe.recv()
            lease.close()
    finally:
        pipe.close()


class LeaseProcessTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("agent_huddle.leases"), "agent_huddle.leases is missing")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "seat.lock"
        self.context = multiprocessing.get_context("spawn")

    def actor(self):
        parent, child = self.context.Pipe()
        proc = self.context.Process(target=_hold, args=(self.path, child))
        proc.start()
        child.close()

        def cleanup():
            if proc.is_alive():
                proc.kill()
            proc.join(5)
            parent.close()
            proc.close()

        self.addCleanup(cleanup)
        self.assertTrue(parent.poll(5), "try_acquire did not return promptly")
        return proc, parent.recv()

    def test_live_owner_rejects_an_independent_contender(self):
        owner, held = self.actor()
        self.assertIs(held, True)
        contender, acquired = self.actor()
        self.assertIs(acquired, False)
        contender.join(5)
        self.assertEqual(contender.exitcode, 0)
        self.assertTrue(owner.is_alive())

    def test_process_death_releases_without_cleanup_or_expiry(self):
        owner, held = self.actor()
        self.assertIs(held, True)
        owner.kill()  # SIGKILL on POSIX, TerminateProcess on Windows; no Python finally or close().
        owner.join(5)
        self.assertIsNotNone(owner.exitcode)
        self.assertNotEqual(owner.exitcode, 0)
        _, acquired = self.actor()  # Exactly the same seat. No sweeper, wall clock or sleep.
        self.assertIs(acquired, True)


class LeaseFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "mail"
        self.root.mkdir(mode=0o700)

    def test_a_held_lease_refuses_another_handle_until_it_is_closed(self):
        from agent_huddle.leases import Lease, lease_path
        path = lease_path(self.root, "demo", "builder-work")
        first = Lease.try_acquire(path)
        self.assertIsNotNone(first)
        self.assertIsNone(Lease.try_acquire(path))
        first.close()
        first.close()  # a second close does nothing
        again = Lease.try_acquire(path)
        self.assertIsNotNone(again)
        again.close()

    def test_each_seat_has_its_own_private_lock_file_in_the_lease_directory(self):
        from agent_huddle.leases import Lease, lease_path
        path = lease_path(self.root, "demo", "builder-work")
        self.assertEqual(path.parent, self.root / "leases")
        self.assertEqual(path.name, hashlib.sha256(json.dumps(["demo", "builder-work"]).encode()).hexdigest() + ".lock")
        other = lease_path(self.root, "demo", "builder-review")
        self.assertNotEqual(path, other)
        leases = [Lease.try_acquire(path), Lease.try_acquire(other)]
        self.assertNotIn(None, leases)
        for lease in leases:
            lease.close()
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_a_symlink_or_a_directory_is_never_locked(self):
        from agent_huddle.leases import Lease, lease_path
        target = self.root / "elsewhere.lock"
        target.touch()
        path = lease_path(self.root, "demo", "builder-work")
        path.parent.mkdir(mode=0o700)
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            Lease.try_acquire(path)
        path.unlink()
        path.mkdir()
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            Lease.try_acquire(path)
        path.rmdir()
        path.parent.rmdir()
        (self.root / "real").mkdir(mode=0o700)
        path.parent.symlink_to(self.root / "real")
        with self.assertRaisesRegex(ValueError, "symlink"):
            Lease.try_acquire(path)
        self.assertEqual(list((self.root / "real").iterdir()), [])


async def _lease_stdio(argv, *, cwd, env):
    """Read each response before the next call; L1 dispatches tool calls concurrently and can cut them off on EOF."""
    process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

    async def send(method, params, idx=None):
        data = {"jsonrpc": "2.0", "method": method, "params": params}
        if idx is not None:
            data["id"] = idx
        process.stdin.write((json.dumps(data) + "\n").encode())
        await process.stdin.drain()
        if idx is None:
            return
        while line := await process.stdout.readline():
            reply = json.loads(line)
            if "method" in reply and "id" not in reply:
                continue  # Server notifications have no response.
            if reply.get("jsonrpc") != "2.0" or reply.get("id") != idx or not isinstance(reply.get("result"), dict):
                raise AssertionError(f"expected MCP response {idx} for {method}")
            return reply["result"]
        raise AssertionError(f"unexpected EOF waiting for MCP response {idx} for {method}")

    try:
        init = await send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                          "clientInfo": {"name": "lease-test", "version": "1"}}, 1)
        if init.get("protocolVersion") != "2025-11-25":
            raise AssertionError("the adapter did not negotiate the requested L1 protocol")
        await send("notifications/initialized", {})
        info = await send("tools/call", {"name": "huddle_info", "arguments": {}}, 2)
        denied = await send("tools/call", {"name": "huddle_join", "arguments": {"channel": "review"}}, 3)
        process.stdin.close()
        if await process.wait() != 0:
            raise AssertionError("the adapter exited unsuccessfully after the join result")
        return info, denied
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(process.communicate(), timeout=1)


class CliLeaseIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        self.workspace = top / "workspace"
        self.workspace.mkdir()
        self.home = top / "home"
        self.home.mkdir()
        self.root = top / "mailbox"
        create_configuration(self.root, "demo", ["cursor", "reviewer"])
        Mailbox(self.root, load_configuration(self.root)).close()
        bind(self.workspace, self.root, "demo", "review", {})
        source = str(Path(agent_huddle.__file__).resolve().parents[1])
        self.env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if k in os.environ}
        self.env.update(PYTHONPATH=source, HOME=str(self.home), USERPROFILE=str(self.home),
                        LOCALAPPDATA=str(self.home / "AppData"), XDG_CONFIG_HOME=str(self.home / "config"),
                        XDG_STATE_HOME=str(self.home / "state"), TMPDIR=str(top), TEMP=str(top), TMP=str(top))
        first = self.run_cli(["team-join", "--agent", "cursor", "--session", "cli-owner", "--channel", "review"])
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)["identity"], "cursor-review")

    def run_cli(self, args):
        return subprocess.run([sys.executable, "-B", "-m", "agent_huddle", *args], env=self.env, cwd=self.workspace,
                              capture_output=True, text=True, timeout=10)

    def assert_cli_still_owns_seat(self):
        db = sqlite3.connect((self.root / "mailbox.sqlite3").as_uri() + "?mode=ro", uri=True)
        try:
            self.assertEqual(db.execute("SELECT session FROM seats WHERE project=? AND identity=?",
                                        ("demo", "cursor-review")).fetchone(), ("cli-owner",))
        finally:
            db.close()

    def test_operator_release_previews_then_releases_only_the_named_seat(self):
        self.assertEqual(self.run_cli(["team-join", "--agent", "reviewer", "--session", "second-holder",
                                       "--channel", "review"]).returncode, 0)
        args = ["--root", str(self.root), "seats", "release", "--project", "demo", "--seat", "cursor-review"]

        def release(*flags):
            result = self.run_cli([*args, *flags])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("cli-owner", result.stdout)
            return json.loads(result.stdout)

        self.assertEqual(release(), {"project": "demo", "seat": "cursor-review",
                                     "dry_run": True, "held": True, "released": False,
                                     "host": None, "role": "cursor", "last_write": None})
        self.assert_cli_still_owns_seat()
        self.assertTrue(release("--yes")["released"])
        self.assertFalse(release("--yes")["released"])
        with closing(sqlite3.connect(self.root / "mailbox.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT identity FROM seats").fetchall(), [("reviewer-review",)])

    def test_plain_cli_exit_leaves_its_original_seat_held(self):
        other = self.run_cli(["team-join", "--agent", "cursor", "--session", "cli-other", "--channel", "review"])
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("held", other.stdout + other.stderr)
        self.assert_cli_still_owns_seat()

    def test_adapter_cannot_reclaim_a_cli_only_seat_after_its_owner_exits(self):
        if importlib.util.find_spec("agent_huddle.adapter") is None:
            self.skipTest("integration: the stdlib adapter is not built yet")
        flags = ["mcp", "--host", "cursor", "--workspace", str(self.workspace)]
        help_result = self.run_cli(["mcp", "--help"])
        if help_result.returncode and "invalid choice" in help_result.stderr:
            self.skipTest("integration: the adapter is not yet wired to the public mcp command")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        local = Path(self.env["LOCALAPPDATA"] if os.name == "nt" else self.env["XDG_CONFIG_HOME"])
        key = local / "agent-huddle" / "machine.key"
        key.parent.mkdir(mode=0o700, parents=True)
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(os.urandom(32))
        argv = [sys.executable, "-B", "-m", "agent_huddle", *flags]
        info, denied = asyncio.run(asyncio.wait_for(_lease_stdio(argv, cwd=self.workspace, env=self.env), timeout=10))
        self.assertFalse(info.get("isError", False))
        body = info.get("structuredContent") or json.loads(info["content"][0]["text"])
        self.assertEqual(body.get("project"), "demo", "adapter must have found the disposable project")
        self.assertIs(denied.get("isError"), True)
        self.assertRegex(" ".join(c.get("text", "") for c in denied["content"]), r"(?i)held|occupied")
        self.assert_cli_still_owns_seat()


if __name__ == "__main__":
    unittest.main()
