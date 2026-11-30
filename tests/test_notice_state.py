"""Caller-side cooldown state for `notices --text --cooldown`: location, naming, refusals, atomic private writes."""
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

from agent_huddle.channels import ProtocolError
from agent_huddle.cli import entrypoint
from agent_huddle.notice_state import due, record, state_file


def cli(*argv):
    """The CLI in this process, so a test can stand in another Python version's pathlib."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", ["agent-huddle", *argv]), redirect_stdout(out), redirect_stderr(err):
        code = entrypoint()
    return code, out.getvalue(), err.getvalue()


def resolve_until_312(path, strict=False):
    """Path.resolve() on 3.10-3.12: a symlink loop raises RuntimeError, strict or not."""
    try:
        os.stat(os.path.realpath(path))
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RuntimeError(f"Symlink loop from {error.filename!r}") from None
    return type(path)(os.path.realpath(path, strict=strict))


def resolve_from_313(path, strict=False):
    """Path.resolve() from 3.13 is os.path.realpath(): a loop raises nothing unless strict."""
    return type(path)(os.path.realpath(path, strict=strict))


def lenient(query):
    """A Path query as Python 3.14 has it: False for any OSError, not only for a missing file."""
    def answer(path, *args, **kwargs):
        try:
            return query(path, *args, **kwargs)
        except OSError:
            return False
    return answer


@contextmanager
def pathlib_from_314():
    with ExitStack() as stack:
        for name in ("exists", "is_dir", "is_file", "is_symlink"):
            stack.enter_context(mock.patch.object(Path, name, lenient(getattr(Path, name))))
        yield


class NoticeStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.root = self.top / "mail"
        self.root.mkdir()
        state = str(self.top / "state")
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": state, "LOCALAPPDATA": state, "HOME": str(self.top / "home")})
        env.start()
        self.addCleanup(env.stop)

    def test_both_platform_locations_point_into_the_test_directory(self):
        self.assertEqual((os.environ["XDG_STATE_HOME"], os.environ["LOCALAPPDATA"]), (str(self.top / "state"),) * 2)

    def path(self, root=None, project="demo", agent="claude-work"):
        return state_file(root or self.root, project, agent)

    @unittest.skipIf(os.name == "nt", "XDG_STATE_HOME is the POSIX location")
    def test_location_is_per_user_and_the_name_hashes_the_store_and_seat(self):
        path = self.path()
        self.assertEqual(path.parent, self.top / "state" / "agent-huddle" / "notices")
        self.assertRegex(path.name, r"\A[0-9a-f]{64}\.json\Z")
        self.assertEqual(self.path(root=self.root / "sub" / ".."), path)  # the store's resolved path
        others = {self.path(root=self.top / "mail2"), self.path(project="other"), self.path(agent="claude-other")}
        self.assertEqual(len(others - {path}), 3)
        for unset in (True, False):
            with self.subTest(unset=unset), mock.patch.dict(os.environ, {"XDG_STATE_HOME": ""}):
                if unset:
                    del os.environ["XDG_STATE_HOME"]
                self.assertEqual(self.path().parent, self.top / "home" / ".local" / "state" / "agent-huddle" / "notices")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "relative/state"}):
            with self.assertRaisesRegex(ProtocolError, "absolute"):
                self.path()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "inside")}):
            with self.assertRaisesRegex(ProtocolError, "outside the mailbox root"):
                self.path()
        self.assertFalse((self.top / "state").exists())  # naming the file creates nothing

    def test_a_case_variant_of_the_root_is_still_the_root(self):
        variant = self.top / "MAIL"
        if not variant.exists():
            self.skipTest("this filesystem is case-sensitive: MAIL is another directory")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(variant / "state")}):
            with self.assertRaisesRegex(ProtocolError, "outside the mailbox root"):
                self.path()

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlink_loop_in_the_state_location_is_a_json_error_on_every_python(self):
        loop = self.top / "loop"
        loop.symlink_to(loop)
        root = ("--root", str(self.root))
        self.assertEqual(cli(*root, "init", "--project", "demo", "--agents", "builder", "reviewer")[0], 0)
        self.assertEqual(cli(*root, "send", "--project", "demo", "--sender", "builder", "--recipient", "reviewer",
                             "--id", "one", "--body", "hello")[0], 0)
        for name, resolve in (("3.10-3.12", resolve_until_312), ("3.13+", resolve_from_313)):
            with self.subTest(resolve=name), mock.patch.object(Path, "resolve", resolve), \
                    mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(loop)}):
                with self.assertRaisesRegex(ProtocolError, "symlink loop"):
                    self.path()
                code, out, err = cli(*root, "notices", "--project", "demo", "--agent", "reviewer", "--text", "--cooldown", "300")
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("symlink loop", json.loads(err)["error"])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX search permission, which root bypasses")
    def test_an_entry_that_cannot_be_examined_is_an_error_not_absent_on_every_python(self):
        path = self.path()
        record(path, 1, 1.0)
        locked = self.top / "locked"
        (locked / "mail").mkdir(parents=True)
        for directory in (path.parent.parent, locked):  # their entries can no longer be looked at
            directory.chmod(0o600)
            self.addCleanup(directory.chmod, 0o700)
        for name, pathlib in (("native", nullcontext()), ("3.14", pathlib_from_314())):
            with self.subTest(pathlib=name), pathlib:
                with self.assertRaises(PermissionError):  # not "no symlink and no directory there"
                    due(path, 1, 300, 1.0)
                with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.top / "state-other")}):
                    with self.assertRaises(PermissionError):  # not "a root that does not exist yet"
                        state_file(locked / "mail", "demo", "claude-work")

    @unittest.skipUnless(os.name == "nt", "LOCALAPPDATA is the Windows location")
    def test_windows_location_is_local_app_data(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.top / "local")}):
            self.assertEqual(self.path().parent, self.top / "local" / "agent-huddle" / "notices")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            with self.assertRaisesRegex(ProtocolError, "LOCALAPPDATA"):
                self.path()

    def test_due_unless_the_same_marker_was_said_inside_the_cooldown(self):
        path = self.path()
        self.assertTrue(due(path, [7, 9, 5], 300, 1000.0))  # never printed
        record(path, [7, 9, 5], 1000.0)
        self.assertEqual(json.loads(path.read_text()), {"marker": [7, 9, 5], "printed_at": 1000.0})
        self.assertFalse(due(path, [7, 9, 5], 300, 1299.0))
        self.assertTrue(due(path, [7, 9, 6], 300, 1000.0))  # a newer arrival
        self.assertTrue(due(path, [7, 9, 4], 300, 1000.0))  # rowids went back: the store was replaced
        self.assertTrue(due(path, [7, 8, 5], 300, 1000.0))  # another database file at the same path
        self.assertTrue(due(path, [7, 9, 5], 300, 1300.0))  # the window has passed
        self.assertTrue(due(path, [7, 9, 5], 300, 999.0))  # a clock that went back: when in doubt, speak

    def test_unusable_state_is_due_and_record_rewrites_it(self):
        path, marker = self.path(), [7, 9, 1]
        record(path, marker, 1.0)
        valid = path.read_bytes()
        for content in (b"", b"not json", b"\xff\xfe", b"[]", b'{"marker": [7, 9, 1]}', b'{"marker": 1, "printed_at": 1}',
                        b'{"marker": [7, 9, true], "printed_at": 1}', b'{"marker": [7, 9, 1], "printed_at": NaN}',
                        b'{"marker": [7, 9, 1], "printed_at": "1"}', b'{"marker": [7, 9, 1], "printed_at": 1, "extra": 2}',
                        valid + b" " * 300):
            with self.subTest(content=content[:40]):
                path.write_bytes(content)
                self.assertTrue(due(path, marker, 300, 1.0))
                record(path, marker, 1.0)
                self.assertFalse(due(path, marker, 300, 1.0))
        if os.name != "nt" and os.geteuid() != 0:
            path.chmod(0)
            self.assertTrue(due(path, marker, 300, 1.0))  # unreadable
            record(path, marker, 1.0)
            self.assertFalse(due(path, marker, 300, 1.0))

    def test_an_entry_record_could_not_replace_or_write_into_is_refused(self):
        path = self.path()
        path.mkdir(parents=True)  # os.replace cannot put a file over a directory
        for call in (self.path, lambda: due(path, 1, 300, 1.0), lambda: record(path, 1, 1.0)):
            with self.assertRaisesRegex(ProtocolError, "refusing a directory"):
                call()
        self.assertTrue(path.is_dir())
        path.rmdir()
        path.parent.rmdir()
        path.parent.write_text("")  # a file where the notices/ directory belongs
        for call in (self.path, lambda: due(path, 1, 300, 1.0)):
            with self.assertRaisesRegex(ProtocolError, "refusing a non-directory"):
                call()

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_record_is_private_and_atomic(self):
        path = self.path()
        record(path, 1, 1.0)
        record(path, 2, 2.0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for directory in (path.parent, path.parent.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])  # no temporary file left
        with mock.patch("agent_huddle.notice_state.os.replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                record(path, 3, 3.0)
        self.assertEqual(json.loads(path.read_text()), {"marker": 2, "printed_at": 2.0})
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    @unittest.skipIf(os.name == "nt", "POSIX owners and modes: Windows skips them, as for team files")
    def test_a_state_directory_another_account_owns_or_may_write_is_refused(self):
        for name in ("agent-huddle", "notices"):
            with self.subTest(directory=name), mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.top / ("state-" + name))}):
                path = self.path()
                record(path, 1, 1.0)
                directory = path.parent if name == "notices" else path.parent.parent
                for mode, uid, error in ((0o777, os.getuid(), "writable by another account"),
                                         (0o700, os.getuid() + 1, "not owned by the current user")):
                    directory.chmod(mode)
                    with mock.patch("os.getuid", return_value=uid):
                        for call in (self.path, lambda: due(path, 1, 300, 1.0), lambda: record(path, 2, 2.0)):
                            with self.assertRaisesRegex(ProtocolError, error):
                                call()
                self.assertEqual(json.loads(path.read_text())["marker"], 1)  # nothing was written

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_symlinked_directory_or_file_is_refused(self):
        elsewhere = self.top / "elsewhere"
        elsewhere.mkdir()
        for name, link in (("file", lambda p: p), ("notices", lambda p: p.parent), ("agent-huddle", lambda p: p.parent.parent)):
            with self.subTest(link=name), mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.top / ("state-" + name))}):
                path = self.path()
                record(path, 1, 1.0)
                linked = link(path)
                target = elsewhere / name
                linked.rename(target)
                linked.symlink_to(target)
                for call in (self.path, lambda: due(path, 1, 300, 1.0), lambda: record(path, 2, 2.0)):
                    with self.assertRaisesRegex(ProtocolError, "symlink"):
                        call()
                files = [target] if name == "file" else [p for p in target.rglob("*") if p.is_file()]
                self.assertEqual([json.loads(p.read_text())["marker"] for p in files], [1])  # untouched, nothing added


if __name__ == "__main__":
    unittest.main()
