"""Caller-side cooldown state for `notices --text --cooldown`: location, naming, refusals, atomic private writes."""
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_huddle import notice_state
from agent_huddle.channels import ProtocolError
from agent_huddle.cli import entrypoint
from agent_huddle.notice_state import due, record, state_file, turn

SRC = Path(__file__).resolve().parents[1] / "src"
LINE = "agent-huddle: 1 open message for reviewer (1 queued); read it with the inbox command\n"
# A hook paused inside its turn: after its cooldown check, until the test writes "go". It also says when a lock
# attempt is refused, which means it is waiting for another hook (POSIX: the attempt is fcntl.flock).
PAUSED = """
import os, sys, time
from pathlib import Path
from agent_huddle import cli, notice_state
signals, name, *argv = sys.argv[1:]
signals, checked = Path(signals), notice_state.due

def due(*args):
    answer = checked(*args)
    (signals / (name + "-checked")).touch()
    end = time.monotonic() + 20
    while not (signals / "go").exists():
        if time.monotonic() > end:
            raise SystemExit("never released")
        time.sleep(0.01)
    return answer

notice_state.due = due
if os.name != "nt":
    import fcntl
    flock = fcntl.flock

    def watched(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            (signals / (name + "-waiting")).touch()
            raise
    fcntl.flock = watched
sys.argv = ["agent-huddle", *argv]
sys.exit(cli.entrypoint())
"""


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
        # Both platform locations: Windows reads LOCALAPPDATA, and its disks are where this case comes up.
        state = str(variant / "state")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": state, "LOCALAPPDATA": state}):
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

    def mail(self):
        """One open message for the reviewer seat; returns the hook's command for that seat."""
        root = ("--root", str(self.root))
        self.assertEqual(cli(*root, "init", "--project", "demo", "--agents", "builder", "reviewer")[0], 0)
        self.assertEqual(cli(*root, "send", "--project", "demo", "--sender", "builder", "--recipient", "reviewer",
                             "--id", "one", "--body", "hello")[0], 0)
        return (*root, "notices", "--project", "demo", "--agent", "reviewer", "--text", "--cooldown", "900")

    def hook(self, *argv, paused=None):
        """The hook as its own process; paused=(signals, name) stops it inside its turn until the test says go."""
        script = ["-c", PAUSED, str(paused[0]), paused[1]] if paused else ["-c", "from agent_huddle.cli import "
                                                                           "entrypoint; raise SystemExit(entrypoint())"]
        process = subprocess.Popen([sys.executable, "-B", *script, *argv], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(SRC)})
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def until(self, *signals):
        end = time.monotonic() + 15
        while not any(os.path.exists(signal) for signal in signals):
            self.assertLess(time.monotonic(), end, f"none of {[signal.name for signal in signals]} came")
            time.sleep(0.01)

    @unittest.skipIf(os.name == "nt", "the paused hook watches fcntl.flock to know the other one waits")
    def test_overlapping_hooks_for_one_seat_print_the_line_once(self):
        argv, signals = self.mail(), self.top / "signals"
        signals.mkdir()
        first = self.hook(*argv, paused=(signals, "1"))
        self.until(signals / "1-checked")  # inside its turn, about to print and record
        second = self.hook(*argv, paused=(signals, "2"))
        self.until(signals / "2-waiting", signals / "2-checked")  # refused the lock, or (with none) checked too
        (signals / "go").touch()
        outputs = [process.communicate(timeout=20) for process in (first, second)]
        self.assertEqual((first.returncode, second.returncode), (0, 0), outputs)
        self.assertEqual([out for out, _ in outputs], [LINE, ""])  # the second waited, then read the first's record
        self.assertTrue((signals / "2-checked").exists())  # it did check once its turn came: it did not give up

    def test_a_hook_that_waits_past_the_bound_prints_nothing_and_exits_0(self):
        argv, signals = self.mail(), self.top / "signals"
        signals.mkdir()
        first = self.hook(*argv, paused=(signals, "1"))
        self.until(signals / "1-checked")  # holds the turn until told to go
        start = time.monotonic()
        second = self.hook(*argv)
        out, err = second.communicate(timeout=20)
        waited = time.monotonic() - start
        self.assertEqual((second.returncode, out, err), (0, "", ""))  # another hook is announcing for this seat
        self.assertTrue(1.5 < waited < 10, waited)  # about 2 seconds
        (signals / "go").touch()
        self.assertEqual(first.communicate(timeout=20), (LINE, ""))

    def test_a_hook_reads_the_clock_once_its_turn_comes(self):
        # Read before the wait, the other hook's record would be later than this hook's time: a clock gone back, due.
        argv = self.mail()
        path = state_file(self.root, "demo", "reviewer")
        self.assertEqual(cli(*argv), (0, LINE, ""))
        marker = json.loads(path.read_text())["marker"]
        path.unlink()  # due again
        refused, tried, said = threading.Event(), notice_state._try_lock, []

        def watched(fd):
            held = tried(fd)
            if not held:
                refused.set()
            return held
        with mock.patch.object(notice_state, "_try_lock", watched), turn(path) as held:
            self.assertTrue(held)
            hook = threading.Thread(target=lambda: said.append(cli(*argv)))
            hook.start()
            self.assertTrue(refused.wait(10))  # it has listed the mail and waits for this turn
            record(path, marker, time.time())  # meanwhile this one printed and remembered it
        hook.join(10)
        self.assertEqual(said, [(0, "", "")])

    @unittest.skipIf(os.name == "nt", "symlinks, FIFOs and POSIX modes")
    def test_the_lock_beside_the_state_is_private_and_never_a_symlink_or_a_special_file(self):
        argv = self.mail()
        path = state_file(self.root, "demo", "reviewer")
        lock = path.with_suffix(".lock")
        self.assertEqual(cli(*argv), (0, LINE, ""))
        status = os.lstat(lock)
        self.assertTrue(stat.S_ISREG(status.st_mode))
        self.assertEqual((stat.S_IMODE(status.st_mode), status.st_size), (0o600, 0))  # private, and holds nothing
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name, lock.name])
        elsewhere = self.top / "elsewhere"
        elsewhere.write_text("")
        for name, make, error in (("symlink", lambda: lock.symlink_to(elsewhere), "symlink"),
                                  ("directory", lock.mkdir, "non-regular"),
                                  ("fifo", lambda: os.mkfifo(lock, 0o600), "non-regular")):
            with self.subTest(lock=name):
                path.unlink()  # so the line would be due again
                lock.unlink()
                make()
                code, out, err = cli(*argv)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(error, json.loads(err)["error"])
                self.assertFalse(os.path.lexists(path))  # refused before anything was printed or remembered
                (lock.rmdir if name == "directory" else lock.unlink)()
                self.assertEqual(cli(*argv), (0, LINE, ""))
        self.assertEqual(elsewhere.read_text(), "")  # never opened through the link

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX write permission, which root bypasses")
    def test_a_state_the_hook_cannot_write_still_lets_it_say_the_line(self):
        # A sandboxed hook may pass through the state directory but not write it: no lock, so due() decides alone.
        argv = self.mail()
        path = state_file(self.root, "demo", "reviewer")
        home = self.top / "state"
        home.mkdir(mode=0o500)
        self.addCleanup(home.chmod, 0o700)
        code, out, err = cli(*argv)
        self.assertEqual((code, out), (2, LINE), err)  # said, then remembering it failed
        self.assertIn("Permission denied", json.loads(err)["error"])
        home.chmod(0o700)
        self.assertEqual(cli(*argv), (0, LINE, ""))  # writable again: said, remembered, and the lock made
        path.unlink()  # due again
        path.with_suffix(".lock").chmod(0o400)  # a lock file this account may not open for writing
        self.assertEqual(cli(*argv), (0, LINE, ""))
        self.assertEqual(cli(*argv), (0, "", ""))  # remembered without the lock: the cooldown still holds

    def test_a_file_system_without_locks_still_lets_the_hook_speak_but_a_busy_lock_does_not(self):
        argv = self.mail()
        path = state_file(self.root, "demo", "reviewer")
        module, name = (notice_state.msvcrt, "locking") if os.name == "nt" else (notice_state.fcntl, "flock")
        for number in (errno.ENOLCK, errno.EOPNOTSUPP):  # as some NFS and FUSE mounts answer
            with self.subTest(error=errno.errorcode[number]), \
                    mock.patch.object(module, name, side_effect=OSError(number, os.strerror(number))):
                self.assertEqual(cli(*argv), (0, LINE, ""))  # no lock to take: due() decides alone
                self.assertEqual(cli(*argv), (0, "", ""))  # and the record still holds the cooldown
                path.unlink()
        busy = PermissionError(errno.EACCES, "held") if os.name == "nt" else BlockingIOError(errno.EWOULDBLOCK, "held")
        with mock.patch.object(module, name, side_effect=busy), mock.patch.object(notice_state, "_WAIT", 0.2):
            self.assertEqual(cli(*argv), (0, "", ""))  # held by another hook past the bound: that one says the line
        self.assertFalse(os.path.lexists(path))

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "symlinks and POSIX modes, which root bypasses")
    def test_an_unsafe_entry_is_refused_before_printing_even_where_nothing_can_be_written(self):
        # Made after the location was first checked, as a racing process could: going on without a lock is for a
        # safe location that cannot be written, never for an unsafe one.
        argv, missing = self.mail(), self.top / "missing"
        home = self.top / "state"
        notices = home / "agent-huddle" / "notices"
        path = state_file(self.root, "demo", "reviewer")
        lock = path.with_suffix(".lock")

        def dangling_directory():  # creating the directory fails on it, and nothing else there can be written
            home.mkdir()
            notices.parent.symlink_to(missing)
            home.chmod(0o500)

        def file_for_directory():
            notices.parent.mkdir(parents=True)
            notices.write_text("")
            notices.parent.chmod(0o500)

        def directory_others_may_write():
            notices.mkdir(parents=True)
            notices.chmod(0o777)

        def dangling_lock():  # opening the lock would fail on it
            notices.mkdir(parents=True)
            lock.symlink_to(missing)
            notices.chmod(0o500)

        for make, error in ((dangling_directory, "symlink"), (file_for_directory, "non-directory"),
                            (directory_others_may_write, "writable by another account"), (dangling_lock, "symlink")):
            with self.subTest(entry=make.__name__):
                def late(*args):
                    found = state_file(*args)
                    make()
                    return found
                try:
                    with mock.patch.object(notice_state, "state_file", late):
                        code, out, err = cli(*argv)
                    with self.assertRaisesRegex(ProtocolError, error), turn(path):  # refused by the turn itself
                        self.fail("given a turn")
                finally:
                    for directory in (home, notices.parent, notices):
                        if os.path.isdir(directory) and not os.path.islink(directory):
                            directory.chmod(0o700)
                    shutil.rmtree(home)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(error, json.loads(err)["error"])
        self.assertFalse(os.path.lexists(missing))


if __name__ == "__main__":
    unittest.main()
