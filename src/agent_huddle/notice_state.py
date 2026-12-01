"""Caller-side memory for `notices --text --cooldown`: what one user last announced for one seat.

It lives in the user's state directory, never in or under a mailbox root, and nothing here writes a
store: a mailbox may later be shared or served to other machines. Beside each state file is an empty lock
file, so overlapping hooks of one seat take turns wherever it can be locked and the second reads the first
one's record. It is a convenience, not a security boundary: any process of the same account can edit or
delete either, which at worst repeats a line or holds one back until new mail arrives or the cooldown passes.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import time

from .channels import ProtocolError
from .discovery import _owned

_LIMIT = 256  # bytes: one marker and one time, nothing else
_WAIT = 2.0  # seconds a hook waits for another hook of its seat; well inside the recipes' 10-second timeout

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # the first byte, which may lie past the end of the empty file
        except PermissionError:  # EACCES: another process holds it
            return False
        return True
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def state_file(root: Path, project: str, agent: str) -> Path:
    """One file per (store, seat). Its name is a hash, so no path or name appears in it."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ProtocolError("LOCALAPPDATA is not set; notices --cooldown keeps its state there")
    else:
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    if not Path(base).is_absolute():
        raise ProtocolError("the notices --cooldown state directory must be absolute (XDG_STATE_HOME or LOCALAPPDATA)")
    directory = Path(base, "agent-huddle", "notices")
    # A symlink loop is found here, not left to Path.resolve(): that raises RuntimeError for one up to Python 3.12
    # and, from 3.13, nothing in non-strict mode. os.stat follows every link and fails with ELOOP on each version.
    try:
        os.stat(directory)
    except FileNotFoundError:
        pass  # record() creates it
    except OSError as error:
        if error.errno != errno.ELOOP and getattr(error, "winerror", None) != 1921:  # ERROR_CANT_RESOLVE_FILENAME
            raise
        raise ProtocolError(f"the notices --cooldown state directory is in a symlink loop: {directory}") from None
    root = Path(os.path.realpath(root))  # not Path.resolve(): a loop in the root raised RuntimeError before 3.13
    if _inside(directory.resolve(), root):
        raise ProtocolError("the notices --cooldown state directory must be outside the mailbox root")
    key = json.dumps([str(root), project, agent]).encode("utf-8")
    path = directory / (hashlib.sha256(key).hexdigest() + ".json")
    _refuse_unsafe(path)  # on every run, before the store opens: an unsafe location is reported even with no mail
    return path


def _status(path: Path, follow: bool = True) -> os.stat_result | None:
    """The entry's status, or None when nothing is there; any other failure raises.

    Not Path.exists() or is_symlink(): from Python 3.14 they answer False to every OSError, so an entry that
    cannot be examined would pass for an absent one.
    """
    try:
        return os.stat(path) if follow else os.lstat(path)
    except FileNotFoundError:
        return None


def _inside(directory: Path, root: Path) -> bool:
    """Compared by file identity, so a case variant or another alias of the root is the root.

    The spelling check covers a root that does not exist yet, which no existing directory can be.
    """
    if directory.is_relative_to(root):
        return True
    mark = _status(root)
    if mark is None:
        return False
    return any((found := _status(part)) is not None and os.path.samestat(found, mark)
               for part in (directory, *directory.parents))


def _refuse_unsafe(path: Path) -> None:
    """No symlink anywhere in the state, no directory another account owns or may write (the team-file rule), and
    nothing record() could not replace or write into: a directory at the file's place, a non-directory at a directory's.
    At the lock's place only a regular file.
    """
    for part in (path.parent.parent, path.parent, path):
        status = _status(part, follow=False)
        if status is None:
            continue
        if stat.S_ISLNK(status.st_mode):
            raise ProtocolError(f"refusing a symlink in the notices --cooldown state: {part}")
        if stat.S_ISDIR(status.st_mode) != (part != path):
            kind = "directory" if part == path else "non-directory"
            raise ProtocolError(f"refusing a {kind} in the notices --cooldown state: {part}")
        if part != path:
            _owned(part, "the notices --cooldown state directory")
    lock = _lock_file(path)
    status = _status(lock, follow=False)
    if status is not None and not stat.S_ISREG(status.st_mode):  # turn() never replaces it, so it must be a file
        kind = "symlink" if stat.S_ISLNK(status.st_mode) else "non-regular file"
        raise ProtocolError(f"refusing a {kind} in the notices --cooldown state: {lock}")


def _lock_file(path: Path) -> Path:
    return path.with_suffix(".lock")


def _directories(path: Path) -> None:
    """The two private directories, created 0700 when missing, and nothing unsafe in them."""
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _refuse_unsafe(path)


def _open_lock(path: Path) -> int | None:
    """The lock file beside the state, opened; None where it cannot be made or opened though nothing there is
    unsafe (a state the hook may not write, a lock file it may not write). Anything unsafe is refused."""
    try:
        _directories(path)
        return os.open(_lock_file(path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                       | getattr(os, "O_NONBLOCK", 0), 0o600)
    except OSError:
        _refuse_unsafe(path)  # a symlink or a wrong type the mkdir or the open failed on is still refused
        return None


@contextmanager
def turn(path: Path) -> Iterator[bool]:
    """One hook of a seat at a time from due() to record(); yields False when another keeps it past _WAIT.

    An exclusive OS lock on the file beside the state, which is never replaced or removed: deleting a held
    lock file would let a third hook lock a new one. The OS lets go when the process ends. Where no lock can be
    made or taken for another reason (a read-only state, a file system without locks), it yields True holding
    none: due() decides alone, as without the lock, and a record() that cannot write fails after the line.
    """
    fd = _open_lock(path)
    if fd is None:
        yield True
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # swapped in after _refuse_unsafe looked
            raise ProtocolError(f"refusing a non-regular file in the notices --cooldown state: {_lock_file(path)}")
        end = time.monotonic() + _WAIT
        try:
            while not (held := _try_lock(fd)) and time.monotonic() < end:
                time.sleep(0.05)
        except OSError:  # not another hook, which is False, but a lock this file system lacks (ENOLCK, ENOTSUP)
            held = True
        yield held
    finally:
        os.close(fd)


def due(path: Path, marker: list[int], cooldown: float, now: float) -> bool:
    """Print unless the last printed line had this same marker and is younger than the cooldown.

    The marker is [st_dev, st_ino, rowid]: the database file's identity and the seat's newest message.

    A missing file means never printed. An unreadable, malformed or oversized one is due too, and so is
    anything else record() can replace (a FIFO is never waited on): when in doubt the hook speaks, and
    record() then replaces it. A directory, which it cannot replace, is refused before anything prints.
    """
    _refuse_unsafe(path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return True
            data = handle.read(_LIMIT + 1)
        value = json.loads(data) if len(data) <= _LIMIT else None
    except (OSError, ValueError):
        return True
    if not isinstance(value, dict) or set(value) != {"marker", "printed_at"}:
        return True
    last, printed_at = value["marker"], value["printed_at"]
    if type(last) is not list or any(type(n) is not int for n in last):
        return True
    if type(printed_at) not in (int, float) or not math.isfinite(printed_at):
        return True
    # Any difference is new: a later arrival, or another store (restored or re-created) at the same path.
    return marker != last or not 0 <= now - printed_at < cooldown


def record(path: Path, marker: list[int], printed_at: float) -> None:
    """Remember a printed line: a temporary file in the same private directory, then os.replace."""
    _directories(path)
    fd, temporary = tempfile.mkstemp(prefix=".notice-", dir=path.parent)  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(json.dumps({"marker": marker, "printed_at": printed_at}))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
